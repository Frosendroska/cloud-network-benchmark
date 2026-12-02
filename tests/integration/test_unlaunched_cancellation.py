from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import fcntl

import pytest
import os

from cloud_network_benchmark.admission import (
    BudgetLedger, Reconciliation, UnlaunchedCancellationEvidence, load_cost_inputs,
)
from cloud_network_benchmark.config import resolve_campaign
from cloud_network_benchmark.contracts.admission import ReservationEvidence
from cloud_network_benchmark.contracts.common import Evidence, Provider
from cloud_network_benchmark.admission import AdmissionPlan, ReservationRequest, WorkflowAllowance
from tests.fixtures.f11.envelope_factory import make_synthetic_envelopes
from tests.integration.test_f11_ledger import ROOT
from cloud_network_benchmark.financial_controls import check_shared_finances
from cloud_network_benchmark.financial_controls import FinancialError


RID = "609687d8ec5928cde1915b7d2fc2cc49"
ATTEMPT = "20261123T151109Z-exp-903-c7346234"
STAGE = "acceptance-20261123T151109Z-52ef4ee7"


def _ledger(path: Path) -> BudgetLedger:
    return BudgetLedger(path, scope_id="offline-scope",
        utc_now=lambda: datetime(2026, 11, 23, tzinfo=timezone.utc),
        monotonic_now=lambda: 1.0, controller_session_id="session-1")


def _hash_write(path: Path, payload: dict) -> str:
    raw = json.dumps(payload, sort_keys=True).encode()
    path.write_bytes(raw)
    return hashlib.sha256(raw).hexdigest()


def _reservation(book: BudgetLedger, *, attempt: str = ATTEMPT,
                 remap_existing_id: bool = True):
    costs = load_cost_inputs(ROOT / "tests/fixtures/f11/cost-inputs.json")
    campaign, _ = resolve_campaign(ROOT / "configs/tests/exp-903-three-provider-smoke.yaml", ROOT)
    providers = [Provider.AWS, Provider.AZURE, Provider.GCP]
    children = {p.value: f"{attempt}-{p.value}" for p in providers}
    funding = {"primary": Decimal("0.5")}
    before = book.inspect()
    current_spent = sum((Decimal(str(item.get("incurred_usd", "0")))
        for item in before["reservations"].values()), Decimal(0))
    current_active = sum((max(Decimal(str(item["reserved_cost_usd"]))
        - Decimal(str(item.get("incurred_usd", "0")))
        - Decimal(str(item.get("released_usd", "0"))), Decimal(0))
        for item in before["reservations"].values()), Decimal(0))
    allowance = WorkflowAllowance(10, 20, 10, 60, 76, 1, 10, 10,
        "synthetic-test-policy", {p.value: 60 for p in providers})
    request = ReservationRequest(schema_version=2, campaign_id=attempt,
        config_id=campaign.config_id,
        schedule_entry_id=Evidence[str](unavailable_reason="acceptance has no scheduled row"),
        selected_providers=providers, mode=campaign.mode, priority=campaign.admission.priority,
        lifetime_cap_seconds=1200, estimated_cost_usd=Evidence[float](value=.5),
        source_path=costs.source_path, source_sha256=costs.payload_sha256,
        incurred_cost_usd=Evidence[float](value=float(current_spent)),
        active_reserved_usd=Evidence[float](value=float(current_active)),
        outstanding_cleanup=False)
    plan = AdmissionPlan(campaign, children,
        {p.value: f"{attempt}-{p.value}-ns" for p in providers}, costs, allowance,
        funding=funding, cost_envelopes=make_synthetic_envelopes(campaign, children, funding))
    assert book.reserve(request, plan=plan).newly_reserved
    if not remap_existing_id:
        return request, plan
    state = book._read()
    old_id, rec = next(iter(state["reservations"].items()))
    del state["reservations"][old_id]
    state["cleanup_open"] = []
    state["cleanup_blocked"] = []
    rec["reservation_id"] = RID
    rec["request"]["campaign_id"] = attempt
    rec["child_identities"] = children
    rec["provider_cleanup"] = {p.value: True for p in providers}
    rec["cleanup_open"] = False
    rec["lifecycle_terminal"] = True
    rec["creation_claims"] = []
    rec["financial"] = {"authority": {"path": "synthetic/authority.json", "sha256": "a" * 64},
        "binding": {}, "caps": {"project_eur": "10", "working_eur": "10", "protected_eur": "1",
            "personal_cash_eur": "10", "run_eur": "10", "batch_eur": "10", "stage_eur": "10",
            "providers_eur": {p.value: "10" for p in providers}},
        "rate": "1", "gross_eur": "0.50", "cash_eur": "0.50",
        "providers_eur": {"aws": "0.16", "azure": "0.17", "gcp": "0.17"},
        "external_gross_eur": "0", "external_cash_eur": "0", "scope_id": "offline-scope",
        "batch_id": "synthetic-batch", "stage_id": "synthetic-stage"}
    rec.pop("expiry_fingerprint", None)
    rec["evidence"] = ReservationEvidence.model_validate(rec["evidence"]).model_copy(
        update={"reservation_id": Evidence[str](value=RID), "campaign_id": attempt}).model_dump(mode="json")
    for claim in state["claims"].values():
        claim["evidence"] = rec["evidence"]
    for claim in state.get("campaign_claims", {}).values():
        claim["evidence"] = rec["evidence"]
    state["reservations"][RID] = rec
    book._write(state)
    return request, plan


def _proof_files(tmp_path: Path, book: BudgetLedger) -> UnlaunchedCancellationEvidence:
    state = book._read()
    rec = state["reservations"][RID]
    config_digest, runtime_digest = "1" * 64, "2" * 64
    request = rec["request"]
    rec["financial"]["binding"] = {"campaign_id": ATTEMPT, "config_id": "exp-903-acceptance",
        "config_sha256": config_digest, "cost_sha256": request["source_sha256"],
        "run_ids": rec["child_identities"], "namespaces": rec["plan"]["namespaces"],
        "runtime": {"implementation_revision": "70267ec9dd58b0149f281fb66a8d2520b19cfd92",
            "initialized_revisions": ["70267ec9dd58b0149f281fb66a8d2520b19cfd92"],
            "runtime_source": {"sha256": runtime_digest}}}
    book._write(state)
    state = book._read()
    rec = state["reservations"][RID]
    provider_results = {}
    for provider in ("aws", "azure", "gcp"):
        provider_results[provider] = {
            "primary_failure": (f"{provider} protect failed (registered expiry evidence is missing or "
                "mismatched: terraform_plan_review: operator inspection required before saved-plan apply; "
                "deadline expired at /private/tmp/review)")
        }
    terminal = {"stage_id": STAGE, "input_digests": {"V-S1": {
        "config_path": config_digest, "runtime_config_path": runtime_digest}},
        "entries": {"V-S1": {"state": "failed", "result": {
        "cleanup_open": False, "lifecycle_status_complete": False,
        "provider_results": provider_results}}}}
    state_root = tmp_path / "state"
    stage_root = state_root / STAGE
    stage_root.mkdir(parents=True, exist_ok=True)
    driver_path = state_root / ".campaign-driver.lock"
    journal_lock_path = stage_root / "campaign-journal.lock"
    driver_path.touch(); journal_lock_path.touch()
    driver_stat, journal_stat = driver_path.stat(), journal_lock_path.stat()
    recovery = {"schema_version": 1, "attempt_id": ATTEMPT, "reservation_id": RID,
        "controller_session_id": "campaign-acceptance-20261123T151109Z-52ef4ee7",
        "providers": [{"provider": p, "deployment_id": f"{rec['child_identities'][p]}-deployment",
            "expiry_registered": False, "creation_may_have_started": False, "cleanup_open": False,
            "journal_reference": str(stage_root / "V-S1" / p / f"{rec['plan']['namespaces'][p]}" /
                "run" / "deployment" / "attempt.json")}
            for p in ("aws", "azure", "gcp")]}
    owner = {"attempt_id": ATTEMPT, "controller_session_id": recovery["controller_session_id"],
        "state": "terminal", "active_processes": [],
        "observed_at": datetime.now(timezone.utc).isoformat(),
        "proc_scan": {"proc_root": "/proc", "complete": True, "attempt_id": ATTEMPT,
            "boot_id": "synthetic", "uid": os.getuid(), "process_count": 0, "processes": []},
        "locks": {"driver": {"path": str(driver_path), "held_exclusive": True,
                "device": driver_stat.st_dev, "inode": driver_stat.st_ino},
            "journal": {"path": str(journal_lock_path), "held_exclusive": True,
                "device": journal_stat.st_dev, "inode": journal_stat.st_ino}}}
    terminal_path, recovery_path, owner_path = (tmp_path / "terminal.json", tmp_path / "recovery.json",
        tmp_path / "controller-owner.json")
    terminal_hash = _hash_write(terminal_path, terminal)
    recovery_hash = _hash_write(recovery_path, recovery)
    owner_hash = _hash_write(owner_path, owner)
    authority_path = tmp_path / "user-accounting-exception-20261123.json"
    authority_hash = _hash_write(authority_path, {"approved":
        "Cancel independently proven-unused estimates; preserve unchanged EUR154.23 personal-cash ceiling.",
        "not_approved": ["Fabricated final zero invoices"]})
    return UnlaunchedCancellationEvidence(RID, hashlib.sha256(book.path.read_bytes()).hexdigest(),
        "70267ec9dd58b0149f281fb66a8d2520b19cfd92", "cfdd9dda76ee4dbb3f42c08d5dcf364d962545ac",
        str(terminal_path), terminal_hash, str(recovery_path), recovery_hash,
        str(owner_path), owner_hash, str(journal_lock_path), str(driver_path),
        str(authority_path), authority_hash)


def _synthetic_apply(monkeypatch, proof):
    import cloud_network_benchmark.admission as admission
    monkeypatch.setattr(admission, "_live_proc_quiescence",
        lambda stage_id, attempt_id, reservation_id: {"complete": True, "processes": [], "scan_sha256": "0" * 64})


def test_protected_cwd_exception_requires_exact_recorded_identity_and_ancestry():
    import cloud_network_benchmark.admission as admission
    chain = admission._PROTECTED_PROC_CHAINS[65770]
    ancestry = [{"pid": pid, "uid": uid, "ppid": ppid, "start_ticks": ticks,
        "cmdline_sha256": cmd_sha, "argv0": (
            "sshd -D [listener] 1 of 10-100 startups" if pid == 3981 else "captured"),
        "argc": 1} for pid, uid, ppid, ticks, cmd_sha in chain]
    row = {"pid": 65770, "uid": chain[0][1], "start_ticks": chain[0][3],
        "cmdline_sha256": chain[0][4], "cwd": None,
        "cwd_observation": "permission_denied_preexisting_infrastructure",
        "infrastructure_ancestry": ancestry,
        "infrastructure_evidence": {"observation_sha256": admission._PROTECTED_PROC_OBSERVATION_SHA256,
            "ancestry_sha256": admission._PROTECTED_PROC_ANCESTRY_SHA256,
            "boot_id": admission._PROTECTED_PROC_BOOT_ID, "uid": admission._PROTECTED_PROC_UID,
            "clock_ticks": admission._PROTECTED_PROC_CLK_TCK,
            "cap_started_at": admission._PROTECTED_PROC_CAP_START_UTC[RID],
            "cap_start_monotonic": admission._PROTECTED_PROC_CAP_START_MONOTONIC[RID]}}
    scan = {"boot_id": admission._PROTECTED_PROC_BOOT_ID,
        "uid": admission._PROTECTED_PROC_UID}
    assert admission._valid_protected_exception_row(row, scan, RID)
    changed = dict(row, cmdline_sha256="0" * 64)
    assert not admission._valid_protected_exception_row(changed, scan, RID)
    changed_ancestry = [dict(item) for item in ancestry]
    changed_ancestry[1]["ppid"] = 1
    assert not admission._valid_protected_exception_row(
        dict(row, infrastructure_ancestry=changed_ancestry), scan, RID)
    assert not admission._valid_protected_exception_row(
        row, dict(scan, boot_id="different-boot"), RID)
    assert not admission._valid_protected_exception_row(row, scan, "unregistered-reservation")


def test_protected_cwd_exception_reads_each_live_ancestry_identity(tmp_path, monkeypatch):
    import cloud_network_benchmark.admission as admission
    chain = admission._PROTECTED_PROC_CHAINS[65770]
    identities = {pid: {"pid": pid, "uid": uid, "ppid": ppid,
        "start_ticks": ticks, "cmdline_sha256": cmd_sha,
        "argv0": "sshd -D [listener] 1 of 10-100 startups" if pid == 3981 else "captured",
        "argc": 1}
        for pid, uid, ppid, ticks, cmd_sha in chain}
    monkeypatch.setattr(admission, "_proc_identity", lambda _proc, pid: identities[pid])
    monkeypatch.setattr(admission.os, "getuid", lambda: admission._PROTECTED_PROC_UID)
    accepted = admission._protected_proc_exception(
        tmp_path, 65770, RID, admission._PROTECTED_PROC_BOOT_ID)
    assert accepted == list(identities.values())
    identities[65733] = dict(identities[65733], start_ticks=identities[65733]["start_ticks"] + 1)
    assert admission._protected_proc_exception(
        tmp_path, 65770, RID, admission._PROTECTED_PROC_BOOT_ID) is None


def test_o29_protected_cwd_exception_is_bound_to_both_caps_and_full_live_chain(
        tmp_path, monkeypatch):
    import cloud_network_benchmark.admission as admission

    monkeypatch.setattr(admission.os, "getuid", lambda: admission._O29_PROTECTED_PROC_UID)
    monkeypatch.setattr(admission.os, "sysconf", lambda _name: admission._O29_PROTECTED_PROC_CLK_TCK)
    identities = {}
    for chain in admission._O29_PROTECTED_PROC_CHAINS.values():
        for pid, uid, ppid, start_ticks, cmd_sha in chain:
            identities[pid] = {"pid": pid, "uid": uid, "ppid": ppid,
                "start_ticks": start_ticks, "cmdline_sha256": cmd_sha,
                "argv0": ("sshd -D [listener] 1 of 10-100 startups" if pid == 3981 else "captured"),
                "argc": 1}
    monkeypatch.setattr(admission, "_proc_identity", lambda _proc, pid: identities[pid])

    for reservation_id in admission._O29_RESERVATION_IDS:
        cap = admission._O29_PROTECTED_PROC_CAP_START_MONOTONIC[reservation_id]
        for pid, chain in admission._O29_PROTECTED_PROC_CHAINS.items():
            live = admission._o29_protected_proc_exception(
                tmp_path, pid, reservation_id, admission._O29_PROTECTED_PROC_BOOT_ID)
            assert live == [identities[item[0]] for item in chain]
            row = {"pid": pid, "uid": chain[0][1], "start_ticks": chain[0][3],
                "cmdline_sha256": chain[0][4], "cwd": None,
                "cwd_observation": "permission_denied_preexisting_infrastructure",
                "infrastructure_ancestry": live,
                "infrastructure_evidence": {
                    "observation_path": admission._O29_PROTECTED_PROC_OBSERVATION_PATH,
                    "observation_sha256": admission._O29_PROTECTED_PROC_OBSERVATION_SHA256,
                    "ancestry_path": admission._O29_PROTECTED_PROC_ANCESTRY_PATH,
                    "ancestry_sha256": admission._O29_PROTECTED_PROC_ANCESTRY_SHA256,
                    "boot_id": admission._O29_PROTECTED_PROC_BOOT_ID,
                    "uid": admission._O29_PROTECTED_PROC_UID,
                    "clock_ticks": admission._O29_PROTECTED_PROC_CLK_TCK,
                    "cap_started_at": admission._O29_PROTECTED_PROC_CAP_START_UTC[reservation_id],
                    "cap_start_monotonic": cap}}
            scan = {"boot_id": admission._O29_PROTECTED_PROC_BOOT_ID,
                "uid": admission._O29_PROTECTED_PROC_UID}
            assert admission._valid_o29_protected_exception_row(row, scan, reservation_id)

            changed = dict(row, pid=pid + 1)
            assert not admission._valid_o29_protected_exception_row(changed, scan, reservation_id)
            changed_chain = [dict(item) for item in live]
            changed_chain[0]["start_ticks"] += 1
            assert not admission._valid_o29_protected_exception_row(
                dict(row, infrastructure_ancestry=changed_chain), scan, reservation_id)
            changed_hash = [dict(item) for item in live]
            changed_hash[0]["cmdline_sha256"] = "0" * 64
            assert not admission._valid_o29_protected_exception_row(
                dict(row, infrastructure_ancestry=changed_hash), scan, reservation_id)
            assert not admission._valid_o29_protected_exception_row(
                row, dict(scan, boot_id="other-boot"), reservation_id)
            changed_evidence = dict(row["infrastructure_evidence"],
                ancestry_sha256="0" * 64)
            assert not admission._valid_o29_protected_exception_row(
                dict(row, infrastructure_evidence=changed_evidence), scan, reservation_id)
            for changed_key, bad_value in (("cap_started_at", "2026-11-28T15:45:15Z"),
                    ("cap_start_monotonic", cap - 1), ("uid", 0), ("clock_ticks", 1)):
                changed_evidence = dict(row["infrastructure_evidence"], **{changed_key: bad_value})
                assert not admission._valid_o29_protected_exception_row(
                    dict(row, infrastructure_evidence=changed_evidence), scan, reservation_id)

    first_id = admission._O29_RESERVATION_IDS[0]
    changed_live = dict(identities[3037065], start_ticks=133094778)
    identities[3037065] = changed_live
    assert admission._o29_protected_proc_exception(
        tmp_path, 3037065, first_id, admission._O29_PROTECTED_PROC_BOOT_ID) is None
    assert admission._o29_protected_proc_exception(
        tmp_path, 3037065, first_id, "other-boot") is None
    monkeypatch.setattr(admission.os, "getuid", lambda: admission._O29_PROTECTED_PROC_UID + 1)
    assert admission._o29_protected_proc_exception(
        tmp_path, 3037065, first_id, admission._O29_PROTECTED_PROC_BOOT_ID) is None
    monkeypatch.setattr(admission.os, "getuid", lambda: admission._O29_PROTECTED_PROC_UID)
    monkeypatch.setattr(admission.os, "sysconf", lambda _name: admission._O29_PROTECTED_PROC_CLK_TCK + 1)
    assert admission._o29_protected_proc_exception(
        tmp_path, 3037065, first_id, admission._O29_PROTECTED_PROC_BOOT_ID) is None


def test_sshd_listener_title_normalization_is_exact_and_retains_live_hash():
    import cloud_network_benchmark.admission as admission
    original = "sshd -D [listener] 1 of 10-100 startups"
    current = "sshd: /usr/sbin/sshd -D [listener] 0 of 10-100 startups"
    assert admission._is_pinned_sshd_listener_title(original)
    assert admission._is_pinned_sshd_listener_title(current)
    assert not admission._is_pinned_sshd_listener_title(
        "sshd: /usr/sbin/sshd -D [listener] 2 of 10-100 startups")
    assert not admission._is_pinned_sshd_listener_title(
        "sshd: /usr/sbin/sshd -D [listener] 101 of 10-100 startups")
    assert not admission._is_pinned_sshd_listener_title(
        "sshd: /usr/sbin/sshd -D [listener] unrelated")
    source_identity = admission._PROTECTED_PROC_CHAINS[65770][2]
    observed = {"pid": source_identity[0], "uid": source_identity[1],
        "ppid": source_identity[2], "start_ticks": source_identity[3],
        "cmdline_sha256": "3bc4eb45b04e48e68e71fd8e2f9a9b03c375e334b52a767cd042a39721c05190",
        "argv0": current, "argc": 1}
    assert admission._matches_protected_chain_identity(observed, source_identity)
    observed["cmdline_sha256"] = "0" * 64
    assert not admission._matches_protected_chain_identity(observed, source_identity)
    observed["cmdline_sha256"] = "3bc4eb45b04e48e68e71fd8e2f9a9b03c375e334b52a767cd042a39721c05190"
    observed["argv0"] = "sshd: /usr/sbin/sshd -D [listener] arbitrary"
    assert not admission._matches_protected_chain_identity(observed, source_identity)


def test_proc_scan_does_not_skip_root_owned_directories_with_controller_uid(tmp_path, monkeypatch):
    from types import SimpleNamespace
    import cloud_network_benchmark.admission as admission
    proc = tmp_path / "proc"
    (proc / "sys/kernel/random").mkdir(parents=True)
    (proc / "sys/kernel/random/boot_id").write_text("fixture-boot\n")
    process_dirs = []
    for pid, status in ((123, "Name:\ttarget\nUid:\t25357\t25357\t25357\t25357\n"),
                        (124, "Name:\tunknown\n")):
        process = proc / str(pid)
        process.mkdir()
        fields = ["S", "1"] + ["0"] * 17 + ["500"]
        (process / "stat").write_text(f"{pid} (fixture) " + " ".join(fields))
        (process / "status").write_text(status)
        (process / "cmdline").write_bytes(b"unrelated\x00")
        (process / "cwd").write_text("placeholder")
        process_dirs.append(process)
    original_stat = Path.stat

    def root_owned_proc_dir(path, *args, **kwargs):
        if path in process_dirs:
            return SimpleNamespace(st_uid=0)
        return original_stat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", root_owned_proc_dir)
    monkeypatch.setattr(admission.os, "getuid", lambda: 25357)
    original_readlink = admission.os.readlink

    def denied_process_cwd(path, *args, **kwargs):
        if Path(path) == process_dirs[0] / "cwd":
            raise PermissionError("fixture cwd denied")
        return original_readlink(path, *args, **kwargs)

    monkeypatch.setattr(admission.os, "readlink", denied_process_cwd)
    with pytest.raises(ValueError, match="incomplete"):
        admission._live_proc_quiescence("stage", "attempt", RID, proc_root=proc)


def _synthetic_validated_evidence(proof):
    return {"proof_type": "synthetic transaction-test evidence", "artifacts": [
        {"kind": kind, "path": path, "sha256": digest} for kind, path, digest in (
            ("terminal_journal", proof.terminal_journal_path, proof.terminal_journal_sha256),
            ("lifecycle_recovery", proof.recovery_path, proof.recovery_sha256),
            ("controller_quiescence", proof.controller_quiescence_path, proof.controller_quiescence_sha256))],
        "controller_owner_binding": {"attempt_id": ATTEMPT, "controller_session_id":
            "campaign-acceptance-20261123T151109Z-52ef4ee7", "state": "terminal",
            "driver_lock": {"path": proof.campaign_driver_lock_path, "held_exclusive": True, "device": 1, "inode": 1},
            "journal_lock": {"path": proof.campaign_lock_path, "held_exclusive": True, "device": 1, "inode": 2}}}


def _apply_synthetic(book, proof):
    return book._cancel_proven_unlaunched(proof, preview=False,
        _prevalidated_evidence=_synthetic_validated_evidence(proof))


def _preview_synthetic(book, proof):
    return book._cancel_proven_unlaunched(proof, preview=True,
        _prevalidated_evidence=_synthetic_validated_evidence(proof))


def test_proven_unlaunched_cancellation_restores_once_and_keeps_original_evidence(tmp_path, monkeypatch):
    costs = load_cost_inputs(ROOT / "tests/fixtures/f11/cost-inputs.json")
    book = _ledger(tmp_path / "ledger.json")
    book.initialize(costs)
    request, plan = _reservation(book)
    original = book.inspect()["reservations"][RID]
    before = Decimal(book.inspect()["funding_remaining"]["primary"])
    proof = _proof_files(tmp_path, book)
    _synthetic_apply(monkeypatch, proof)

    result = _apply_synthetic(book, proof)
    after = book.inspect()
    rec = after["reservations"][RID]
    assert result["status"] == "cancelled_unused"
    assert rec["evidence"] == original["evidence"]
    assert rec["request"] == original["request"]
    assert rec["plan"] == original["plan"]
    assert Decimal(after["funding_remaining"]["primary"]) == before + Decimal("0.5")
    snapshot = dict(rec["financial"])
    snapshot.update({"gross_eur": "0", "cash_eur": "0",
        "providers_eur": {name: "0" for name in ("aws", "azure", "gcp")},
        "caps": {"project_eur": "100", "working_eur": "0.75", "protected_eur": "0",
            "personal_cash_eur": "100", "run_eur": "100", "batch_eur": "100", "stage_eur": "100",
            "providers_eur": {name: "100" for name in ("aws", "azure", "gcp")}}})
    check_shared_finances(after, snapshot, remaining_usd=Decimal("0.5"))
    # A later capture has a different fresh process inventory and file digest.
    owner_path = Path(proof.controller_quiescence_path)
    owner = json.loads(owner_path.read_text())
    owner["observed_at"] = datetime.now(timezone.utc).isoformat()
    owner["proc_scan"]["processes"] = [{"pid": 765432, "uid": os.getuid(),
        "start_ticks": 7654321, "cwd": str(tmp_path), "cmdline_sha256": "b" * 64,
        "ancestry_pids": [], "attempt_scope_match": False}]
    owner["proc_scan"]["process_count"] = 1
    fresh_owner_hash = _hash_write(owner_path, owner)
    replay_proof = proof.__class__(**{**proof.__dict__,
        "controller_quiescence_sha256": fresh_owner_hash})
    assert _apply_synthetic(book, replay_proof) == result
    assert book.inspect()["revision"] == after["revision"]
    repeated = book.reserve(request, plan=plan)
    assert repeated.status == "rejected"
    assert repeated.reasons == ("reservation_terminal",)


def test_lock_paths_are_derived_from_deep_provider_attempt_journals(tmp_path):
    import cloud_network_benchmark.admission as admission
    recovery = {"providers": [{"provider": provider, "journal_reference": str(
        tmp_path / STAGE / "V-S1" / provider / "namespace" / "run" / "deployment" / "attempt.json")}
        for provider in ("aws", "azure", "gcp")]}
    driver, journal = admission._cancellation_lock_paths(recovery, STAGE, "V-S1")
    assert driver == tmp_path / ".campaign-driver.lock"
    assert journal == tmp_path / STAGE / "campaign-journal.lock"


def test_real_proof_validator_accepts_the_four_pinned_source_records(tmp_path):
    import cloud_network_benchmark.admission as admission
    bridge = Path("/Users/katya/Desktop/University/Masters/cloud-network-benchmark/build/codex-repairs/review-handoff-20261123")
    cases = [
        ("609687d8ec5928cde1915b7d2fc2cc49", "budget-ledger.after-v6-460.json", "v6-terminal-campaign-journal.json", "v6-V-S1-lifecycle-recovery.json", "V-S1"),
        ("a331c6b0be290a7723782d478a4c4b33", "budget-ledger.after-v6-460.json", "v6-terminal-campaign-journal.json", "v6-V-S3-lifecycle-recovery.json", "V-S3"),
        ("f26710f8218ba3061a480b21337feebd", "budget-ledger.after-retry1-468.json", "actual-retry1-terminal-journal.json", "actual-retry1-V-S1-recovery.json", "V-S1"),
        ("306102d70d8e0cd0533e07e8d1ff4f06", "budget-ledger.after-retry1-468.json", "actual-retry1-terminal-journal.json", "actual-retry1-V-S3-recovery.json", "V-S3"),
    ]
    required = [bridge / name for case in cases for name in case[1:4]]
    authority = bridge / "user-accounting-exception-20261123.json"
    if not authority.is_file() or any(not path.is_file() for path in required):
        pytest.skip("private reviewed source bundle is not attached")

    def digest(path):
        return hashlib.sha256(path.read_bytes()).hexdigest()

    for rid, ledger_name, terminal_name, recovery_name, entry in cases:
        ledger = bridge / ledger_name
        rec = json.loads(ledger.read_text())["reservations"][rid]
        terminal = bridge / terminal_name
        recovery = bridge / recovery_name
        recovery_obj = json.loads(recovery.read_text())
        stage_id = next(spec[0] for spec in admission._UNLAUNCHED_RESERVATIONS.values()
            if spec[2] == recovery_obj["attempt_id"])
        driver, journal = admission._cancellation_lock_paths(recovery_obj, stage_id, entry)
        owner_path = tmp_path / f"owner-{rid}.json"
        owner = {"attempt_id": recovery_obj["attempt_id"],
            "controller_session_id": recovery_obj["controller_session_id"], "state": "terminal",
            "active_processes": [], "observed_at": datetime.now(timezone.utc).isoformat(),
            "proc_scan": {"proc_root": "/proc", "complete": True,
                "attempt_id": recovery_obj["attempt_id"], "boot_id": "offline-fixture",
                "uid": os.getuid(), "process_count": 0, "processes": []},
            "locks": {"driver": {"path": str(driver), "held_exclusive": True, "device": 1, "inode": 1},
                "journal": {"path": str(journal), "held_exclusive": True, "device": 1, "inode": 2}}}
        owner_hash = _hash_write(owner_path, owner)
        azure = {}
        if rid == "306102d70d8e0cd0533e07e8d1ff4f06":
            anchor = bridge / "azure-anchor" / "s3-anchor.json"
            settings = bridge / "azure-anchor" / "s3-settings.json"
            azure = {"azure_anchor_path": str(anchor), "azure_anchor_sha256": digest(anchor),
                "azure_settings_path": str(settings), "azure_settings_sha256": digest(settings)}
        proof = UnlaunchedCancellationEvidence(rid, digest(ledger), admission._UNLAUNCHED_SOURCE_COMMIT,
            admission._UNLAUNCHED_SOURCE_TREE, str(terminal), digest(terminal), str(recovery), digest(recovery),
            str(owner_path), owner_hash, str(journal), str(driver), str(authority), digest(authority), **azure)
        result = admission._verify_unlaunched_cancellation_proof(proof, rec)
        assert result["proof_type"] == "pinned_unlaunched_protection_rejection_v1"
        assert result["reservation_id"] == rid
        if rid == cases[0][0]:
            changed = json.loads(json.dumps(rec))
            changed["financial"]["binding"]["config_id"] = "wrong-config"
            with pytest.raises(ValueError, match="financial binding"):
                admission._verify_unlaunched_cancellation_proof(proof, changed)
            owner["active_processes"] = [{"pid": 123, "start_ticks": 456}]
            owner_hash = _hash_write(owner_path, owner)
            active_owner_proof = proof.__class__(**{**proof.__dict__,
                "controller_quiescence_sha256": owner_hash})
            with pytest.raises(ValueError, match="controller owner is active"):
                admission._verify_unlaunched_cancellation_proof(active_owner_proof, rec)
            owner["active_processes"] = []
            owner_hash = _hash_write(owner_path, owner)
            fresh_proof = proof.__class__(**{**proof.__dict__,
                "controller_quiescence_sha256": owner_hash})
            dummy = tmp_path / "dummy.lock"
            dummy.touch()
            with pytest.raises(ValueError, match="campaign locks do not derive"):
                admission._verify_unlaunched_cancellation_proof(
                    fresh_proof.__class__(**{**fresh_proof.__dict__, "campaign_lock_path": str(dummy)}), rec)
            owner["proc_scan"]["complete"] = False
            owner_hash = _hash_write(owner_path, owner)
            with pytest.raises(ValueError, match="controller owner is active"):
                admission._verify_unlaunched_cancellation_proof(proof.__class__(**{
                    **proof.__dict__, "controller_quiescence_sha256": owner_hash}), rec)


def test_o29_single_member_path_rejects_missing_pin_and_forged_pair_context(monkeypatch):
    """Only the source-bound typed pair entrypoint can reach O29 member logic."""
    import cloud_network_benchmark.admission as admission

    historical = {
        "609687d8ec5928cde1915b7d2fc2cc49",
        "a331c6b0be290a7723782d478a4c4b33",
        "f26710f8218ba3061a480b21337feebd",
        "306102d70d8e0cd0533e07e8d1ff4f06",
    }
    assert set(admission._UNLAUNCHED_RESERVATIONS) == historical
    monkeypatch.setattr(admission, "_O29_ACCOUNTING_AUTHORIZATION_PIN", None)

    proof = UnlaunchedCancellationEvidence(
        reservation_id="6d3f3c457207e55d0bab15a8bc7081cb",
        expected_ledger_sha256="0" * 64,
        source_commit="0" * 40,
        source_tree="0" * 40,
        terminal_journal_path="/does/not/exist/terminal.json",
        terminal_journal_sha256="0" * 64,
        recovery_path="/does/not/exist/recovery.json",
        recovery_sha256="0" * 64,
        controller_quiescence_path="/does/not/exist/owner.json",
        controller_quiescence_sha256="0" * 64,
        campaign_lock_path="/does/not/exist/journal.lock",
        campaign_driver_lock_path="/does/not/exist/driver.lock",
        authority_receipt_path="/does/not/exist/authority.json",
        authority_receipt_sha256="0" * 64,
    )
    with pytest.raises(ValueError, match="genuine accounting Source pin is absent"):
        admission._verify_unlaunched_cancellation_proof(proof, {})
    with pytest.raises(ValueError, match="genuine accounting Source pin is absent"):
        BudgetLedger._cancel_proven_unlaunched(None, proof, preview=True)
    with pytest.raises(ValueError, match="genuine accounting Source pin is absent"):
        BudgetLedger._cancel_proven_unlaunched(None, proof, preview=True,
            _prevalidated_evidence={"proof_type": "caller-supplied"},
            _o29_pair_context={"source": {}})
    monkeypatch.setattr(admission, "_O29_ACCOUNTING_AUTHORIZATION_PIN",
        {"path": "/synthetic/private-source.json", "sha256": "a" * 64})
    with pytest.raises(ValueError, match="exact pair preview/cancel entrypoint"):
        BudgetLedger._cancel_proven_unlaunched(None, proof, preview=False,
            _prevalidated_evidence={"proof_type": "caller-supplied"},
            _o29_pair_context={"source": {}})


def test_o29_partial_pair_accounting_blocks_new_reservations():
    import cloud_network_benchmark.admission as admission

    first, second = admission._O29_RESERVATION_IDS
    untouched = {"reservations": {first: {}, second: {}}, "events": {}}
    assert admission._o29_pair_accounting_incomplete(untouched) is False

    partial = {"reservations": {first: {"financial_terminal_state": "cancelled_unused",
        "financial_cancellation": {"status": "cancelled_unused", "event_id": f"cancel-unused:{first}"}},
        second: {}}, "events": {}}
    assert admission._o29_pair_accounting_incomplete(partial) is True
    assert admission._o29_pair_accounting_incomplete({"reservations": {
        first: partial["reservations"][first]}, "events": {}}) is True
    event_only = {"reservations": {first: {}, second: {}}, "events": {
        f"cancel-unused:{first}": {"payload": {"event_type": "cancelled_unused"}}}}
    assert admission._o29_pair_accounting_incomplete(event_only) is True

    closed = {"reservations": {}, "events": {}}
    for rid in (first, second):
        event_id = f"cancel-unused:{rid}"
        proof_sha = "b" * 64
        payload = {"event_type": "cancelled_unused", "reservation_id": rid,
            "proof_sha256": proof_sha}
        closed["reservations"][rid] = {"financial_terminal_state": "cancelled_unused",
            "financial_cancellation": {"status": "cancelled_unused", "event_id": event_id,
                "proof_sha256": proof_sha,
                "proof": {"verified_evidence": {
                    "accounting_source_sha256": admission._O29_ACCOUNTING_AUTHORIZATION_PIN["sha256"],
                    "artifacts": [{"kind": "user_accounting_authorization",
                        "path": admission._O29_ACCOUNTING_AUTHORIZATION_PIN["path"],
                        "sha256": admission._O29_ACCOUNTING_AUTHORIZATION_PIN["sha256"]}]}}}}
        closed["events"][event_id] = {"payload": payload,
            "digest": hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()}
    assert admission._o29_pair_accounting_incomplete(closed) is False
    closed["events"][f"cancel-unused:{second}"]["payload"]["reservation_id"] = first
    assert admission._o29_pair_accounting_incomplete(closed) is True


def _synthetic_o29_pair(tmp_path, monkeypatch, book):
    """Build bounded temporary O29-shaped artifacts; no real approval is used."""
    import copy
    import cloud_network_benchmark.admission as admission

    ids = ("synthetic-o29-reservation-a", "synthetic-o29-reservation-b")
    stage = "synthetic-o29-stage"
    source_commit, source_tree = "1" * 40, "2" * 40
    terminal_hash = "3" * 64
    attempts = ("synthetic-o29-attempt-a", "synthetic-o29-attempt-b")
    entries = ("SYN-A", "SYN-B")
    configs = ("exp-903-acceptance", "exp-903-acceptance")
    cap_times = ("2026-11-23T00:00:00.000000+00:00", "2026-11-23T00:00:00.000000+00:00")
    cap_ticks = (1.0, 1.0)
    _first_request, _first_plan = _reservation(book)
    second_request, second_plan = _reservation(book, attempt=attempts[1], remap_existing_id=False)
    state = book._read()
    old_rows = {row["request"]["campaign_id"]: row
        for row in state["reservations"].values()}
    for old_id in tuple(state["reservations"]):
        del state["reservations"][old_id]
    state["cleanup_open"] = []
    state["cleanup_blocked"] = []
    child_map = {}
    identities = {}
    rows = {}
    for index, rid in enumerate(ids):
        original_campaign = ATTEMPT if index == 0 else attempts[1]
        row = copy.deepcopy(old_rows[original_campaign])
        attempt, entry, config = attempts[index], entries[index], configs[index]
        children = {provider: f"{attempt}-{provider}" for provider in ("aws", "azure", "gcp")}
        row["reservation_id"] = rid
        row["request"]["campaign_id"] = attempt
        row["request"]["config_id"] = config
        row["child_identities"] = children
        row["plan"]["namespaces"] = {provider: f"{attempt}-{provider}-ns"
            for provider in ("aws", "azure", "gcp")}
        row["cap_start_monotonic"] = cap_ticks[index]
        row["creation_claims"] = []
        row["lifecycle_terminal"] = True
        row["cleanup_open"] = False
        row["provider_cleanup"] = {provider: True for provider in ("aws", "azure", "gcp")}
        row["evidence"]["reservation_id"]["value"] = rid
        row["evidence"]["campaign_id"] = attempt
        row["evidence"]["cap_started_at"]["value"] = cap_times[index].replace("+00:00", "Z")
        financial = row.get("financial")
        if financial is None:
            financial = copy.deepcopy(old_rows[ATTEMPT]["financial"])
            row["financial"] = financial
        config_hash, runtime_hash = ("4" * 64, "5" * 64)
        financial["stage_id"] = stage
        financial["binding"] = {"campaign_id": attempt, "config_id": config,
            "config_sha256": config_hash, "cost_sha256": row["request"]["source_sha256"],
            "run_ids": children, "namespaces": row["plan"]["namespaces"],
            "runtime": {"implementation_revision": source_commit,
                "initialized_revisions": [source_commit], "runtime_source": {"sha256": runtime_hash}}}
        identities[rid] = {"attempt_id": attempt, "stage_id": stage, "entry_id": entry,
            "config_id": config, "cap_started_at": cap_times[index],
            "cap_start_monotonic": cap_ticks[index]}
        child_map[rid] = children
        rows[rid] = row
        state["reservations"][rid] = row
    for claim in state["claims"].values():
        claim["evidence"] = copy.deepcopy(rows[ids[0]]["evidence"])
    for claim in state.get("campaign_claims", {}).values():
        claim["evidence"] = copy.deepcopy(rows[ids[0]]["evidence"])
    # Preserve the original claim maps as historical fixture data. They are
    # immutable during pair accounting and their real sizes are pinned below.
    book._write(state)
    original_path = tmp_path / "SYNTHETIC-original-closed-ledger.json"
    original_path.write_bytes(book.path.read_bytes())
    ledger_hash = hashlib.sha256(original_path.read_bytes()).hexdigest()
    monkeypatch.setattr(admission, "_O29_RESERVATION_IDS", ids)
    monkeypatch.setattr(admission, "_O29_PROTECTED_PROC_CAP_START_MONOTONIC", {
        ids[0]: 1491138.306796962, ids[1]: 1491140.630296985})
    monkeypatch.setattr(admission, "_O29_PROTECTED_PROC_CAP_START_UTC", {
        ids[0]: "2026-11-28T15:45:15.517395+00:00",
        ids[1]: "2026-11-28T15:45:17.840894+00:00"})
    monkeypatch.setattr(admission, "_O29_STAGE_ID", stage)
    monkeypatch.setattr(admission, "_O29_SOURCE_COMMIT", source_commit)
    monkeypatch.setattr(admission, "_O29_SOURCE_TREE", source_tree)
    monkeypatch.setattr(admission, "_O29_LEDGER_SHA256", ledger_hash)
    original = json.loads(original_path.read_text())
    monkeypatch.setattr(admission, "_O29_LEDGER_COUNTS", {
        "reservations": len(original["reservations"]), "claims": len(original["claims"]),
        "campaign_claims": len(original["campaign_claims"]), "events": len(original["events"]),
        "source_history": len(original["source_history"])})
    recovery_hashes = {rid: ("6" if index == 0 else "7") * 64 for index, rid in enumerate(ids)}
    monkeypatch.setattr(admission, "_O29_RECOVERY_SHA256S", recovery_hashes)
    monkeypatch.setattr(admission, "_O29_TERMINAL_JOURNAL_SHA256", terminal_hash)
    monkeypatch.setattr(admission, "_O29_MEMBER_IDENTITIES", identities)
    monkeypatch.setattr(admission, "_O29_APPROVAL_CONVERSATION_ID", "SYNTHETIC-ONLY")
    monkeypatch.setattr(admission, "_O29_APPROVAL_TURN_ID", "questionItemId:SYNTHETIC-ONLY-TURN")
    monkeypatch.setattr(admission, "_O29_APPROVAL_QUESTION_ITEM_ID", "SYNTHETIC-ONLY-TURN")
    monkeypatch.setattr(admission, "_O29_APPROVAL_MESSAGE_SHA256", "8" * 64)
    monkeypatch.setattr(admission, "_O29_APPROVAL_ANSWER", "SYNTHETIC TEST ONLY")

    state_root = tmp_path / "synthetic-state"
    stage_root = state_root / stage
    stage_root.mkdir(parents=True)
    driver_path = state_root / ".campaign-driver.lock"
    journal_path = stage_root / "campaign-journal.lock"
    driver_path.touch()
    journal_path.touch()
    driver_stat, journal_stat = driver_path.stat(), journal_path.stat()
    terminal = {"stage_id": stage, "entries": {}, "input_digests": {}}
    members = []
    recoveries = {}
    owners = {}
    for index, rid in enumerate(ids):
        identity = identities[rid]
        entry = identity["entry_id"]
        config_hash, runtime_hash = "4" * 64, "5" * 64
        terminal["input_digests"][entry] = {"config_path": config_hash,
            "runtime_config_path": runtime_hash}
        terminal["entries"][entry] = {"state": "failed", "result": {
            "cleanup_open": False, "provider_results": {provider: {"primary_failure": (
                f"{provider} protect failed: operator inspection required before saved-plan apply; "
                f"deadline expired; {('expiry_registration: ' if provider == 'azure' else '')}"
                "synthetic pre-apply protection failure")}
                for provider in ("aws", "azure", "gcp")}}}
        journal_references = []
        for provider in ("aws", "azure", "gcp"):
            journal = stage_root / entry / provider / "ns" / "run" / "deployment" / "attempt.json"
            journal.parent.mkdir(parents=True, exist_ok=True)
            journal_references.append({"provider": provider, "journal_reference": str(journal),
                "deployment_id": f"{child_map[rid][provider]}-deployment",
                "expiry_registered": False, "creation_may_have_started": False,
                "cleanup_open": False})
        recovery = {"schema_version": 1, "attempt_id": identity["attempt_id"],
            "reservation_id": rid, "controller_session_id": f"synthetic-session-{index}",
            "providers": journal_references}
        recovery_path = tmp_path / f"SYNTHETIC-recovery-{index}.json"
        actual_recovery_hash = _hash_write(recovery_path, recovery)
        recovery_hashes[rid] = actual_recovery_hash
        recoveries[rid] = recovery_path
        process_rows = []
        for protected_pid, protected_chain in admission._O29_PROTECTED_PROC_CHAINS.items():
            ancestry = [{"pid": pid, "uid": uid, "ppid": ppid,
                "start_ticks": ticks, "cmdline_sha256": cmd_sha,
                "argv0": ("sshd -D [listener] 1 of 10-100 startups" if pid == 3981 else "captured"),
                "argc": 1} for pid, uid, ppid, ticks, cmd_sha in protected_chain]
            process_rows.append({"pid": protected_pid, "uid": protected_chain[0][1],
                "start_ticks": protected_chain[0][3], "cwd": None,
                "cmdline_sha256": protected_chain[0][4],
                "ancestry_pids": [item[0] for item in protected_chain[1:]],
                "attempt_scope_match": False,
                "cwd_observation": "permission_denied_preexisting_infrastructure",
                "infrastructure_ancestry": ancestry,
                "infrastructure_evidence": {
                    "observation_path": admission._O29_PROTECTED_PROC_OBSERVATION_PATH,
                    "observation_sha256": admission._O29_PROTECTED_PROC_OBSERVATION_SHA256,
                    "ancestry_path": admission._O29_PROTECTED_PROC_ANCESTRY_PATH,
                    "ancestry_sha256": admission._O29_PROTECTED_PROC_ANCESTRY_SHA256,
                    "boot_id": admission._O29_PROTECTED_PROC_BOOT_ID,
                    "uid": admission._O29_PROTECTED_PROC_UID,
                    "clock_ticks": admission._O29_PROTECTED_PROC_CLK_TCK,
                    "cap_started_at": admission._O29_PROTECTED_PROC_CAP_START_UTC[rid],
                    "cap_start_monotonic": admission._O29_PROTECTED_PROC_CAP_START_MONOTONIC[rid]}})
        owner = {"attempt_id": identity["attempt_id"],
            "controller_session_id": recovery["controller_session_id"], "state": "terminal",
            "active_processes": [], "observed_at": datetime.now(timezone.utc).isoformat(),
            "proc_scan": {"proc_root": "/proc", "complete": True,
                "attempt_id": identity["attempt_id"],
                "boot_id": admission._O29_PROTECTED_PROC_BOOT_ID,
                "uid": admission._O29_PROTECTED_PROC_UID,
                "process_count": len(process_rows), "processes": process_rows},
            "locks": {"driver": {"path": str(driver_path), "held_exclusive": True,
                    "device": driver_stat.st_dev, "inode": driver_stat.st_ino},
                "journal": {"path": str(journal_path), "held_exclusive": True,
                    "device": journal_stat.st_dev, "inode": journal_stat.st_ino}}}
        owner_path = tmp_path / f"SYNTHETIC-owner-{index}.json"
        _hash_write(owner_path, owner)
        owners[rid] = (owner_path, owner)
    monkeypatch.setattr(admission, "_O29_RECOVERY_SHA256S", recovery_hashes)
    terminal_path = tmp_path / "SYNTHETIC-terminal.json"
    terminal_hash = _hash_write(terminal_path, terminal)
    monkeypatch.setattr(admission, "_O29_TERMINAL_JOURNAL_SHA256", terminal_hash)
    closeout = {"stage_id": stage, "source_revision": source_commit,
        "source_tree": source_tree, "reservation_rows": [
            {"reservation_id": rid, "cleanup_open": False, "lifecycle_terminal": True,
                "provider_cleanup": {provider: True for provider in ("aws", "azure", "gcp")}}
            for rid in ids]}
    closeout_path = tmp_path / "SYNTHETIC-closeout.json"
    closeout_hash = _hash_write(closeout_path, closeout)
    monkeypatch.setattr(admission, "_O29_CLOSEOUT_SHA256", closeout_hash)
    scope = {"reservation_ids": list(ids), "stage_id": stage,
        "source_commit": source_commit, "source_tree": source_tree,
        "ledger_sha256": ledger_hash, "closeout_sha256": closeout_hash,
        "terminal_journal_sha256": terminal_hash, "recovery_sha256s": recovery_hashes}
    verbatim_text = json.dumps([{"questionItemId": "SYNTHETIC-ONLY-TURN",
        "question": "SYNTHETIC O29 700 16 8 15.14 reuse test only",
        "answer": "SYNTHETIC TEST ONLY"}])
    message_hash = hashlib.sha256(verbatim_text.encode("utf-8")).hexdigest()
    monkeypatch.setattr(admission, "_O29_APPROVAL_MESSAGE_SHA256", message_hash)
    source = {"schema_version": 1,
        "kind": "genuine-human-o29-unused-accounting-cancellation",
        "evidence_id": "SYNTHETIC-ONLY-O29", "approved_by": "SYNTHETIC TEST ONLY",
        "approved_at_utc": datetime.now(timezone.utc).isoformat(),
        "decision": "authorize_exact_o29_pair_cancellation_and_funding_reuse",
        "source_message": {"verbatim_text": verbatim_text, "raw_message_sha256": message_hash,
            "conversation_id": "SYNTHETIC-ONLY",
            "turn_id": "questionItemId:SYNTHETIC-ONLY-TURN"},
        "scope": scope, "limits": {"project_eur": "700", "batch_eur": "16",
            "parent_eur": "8", "new_reserve_release_eur": "0"},
        "authorizes_new_run": False, "authorizes_provider_calls": False,
        "authorizes_reserve_release": False, "claims_invoice_zero": False}
    source_path = tmp_path / "SYNTHETIC-only-accounting-source.json"
    source_hash = _hash_write(source_path, source)
    monkeypatch.setattr(admission, "_O29_ACCOUNTING_AUTHORIZATION_PIN",
        {"path": str(source_path), "sha256": source_hash})
    members = tuple(UnlaunchedCancellationEvidence(
        reservation_id=rid, expected_ledger_sha256=ledger_hash,
        source_commit=source_commit, source_tree=source_tree,
        terminal_journal_path=str(terminal_path), terminal_journal_sha256=terminal_hash,
        recovery_path=str(recoveries[rid]), recovery_sha256=recovery_hashes[rid],
        controller_quiescence_path=str(owners[rid][0]),
        controller_quiescence_sha256=hashlib.sha256(owners[rid][0].read_bytes()).hexdigest(),
        campaign_lock_path=str(journal_path), campaign_driver_lock_path=str(driver_path),
        authority_receipt_path=str(source_path), authority_receipt_sha256=source_hash)
        for rid in ids)
    pair = admission.O29PairCancellationEvidence(ledger_hash, str(original_path),
        str(closeout_path), closeout_hash, str(source_path), source_hash, members)
    return pair, original, second_request, second_plan, owners


def test_o29_pair_uses_full_production_preview_cancel_and_partial_recovery(tmp_path, monkeypatch):
    import cloud_network_benchmark.admission as admission

    costs = load_cost_inputs(ROOT / "tests/fixtures/f11/cost-inputs.json")
    book = _ledger(tmp_path / "SYNTHETIC-live-ledger.json")
    book.initialize(costs)
    pair, original, request, plan, owners = _synthetic_o29_pair(tmp_path, monkeypatch, book)
    original_bytes = book.path.read_bytes()
    original_funding = {key: Decimal(value) for key, value in original["funding_remaining"].items()}
    monkeypatch.setattr(admission, "_live_proc_quiescence",
        lambda stage, attempt, reservation: {"complete": True, "processes": [],
            "scan_sha256": "f" * 64})

    # The real source schema, closeout loader, per-member evidence validator,
    # actual campaign lock acquisition, and existing ledger preview all run.
    preview = book.preview_proven_unlaunched_pair(pair)
    assert preview["status"] == "pair_eligible_proven_unused"
    assert book.path.read_bytes() == original_bytes
    assert all(item["status"] == "eligible_proven_unused" for item in preview["members"])

    # Wrong Source identity and a fresh but active owner are independently rejected.
    with pytest.raises(ValueError, match="differs from the reviewed code pin"):
        book.preview_proven_unlaunched_pair(pair.__class__(**{
            **pair.__dict__, "authority_source_path": str(tmp_path / "wrong-source.json")}))
    first_owner_path, first_owner = owners[pair.members[0].reservation_id]
    first_owner["active_processes"] = [{"pid": 12345, "start_ticks": 67890}]
    bad_owner_hash = _hash_write(first_owner_path, first_owner)
    bad_member = pair.members[0].__class__(**{**pair.members[0].__dict__,
        "controller_quiescence_sha256": bad_owner_hash})
    bad_pair = pair.__class__(**{**pair.__dict__, "members": (bad_member, pair.members[1])})
    with pytest.raises(ValueError, match="not quiescent"):
        book.preview_proven_unlaunched_pair(bad_pair)
    first_owner["active_processes"] = []
    _hash_write(first_owner_path, first_owner)
    pair = pair.__class__(**{**pair.__dict__, "members": (
        pair.members[0].__class__(**{**pair.members[0].__dict__,
            "controller_quiescence_sha256": hashlib.sha256(first_owner_path.read_bytes()).hexdigest()}),
        pair.members[1])})

    # The first member uses its actual validator and durable ledger commit. The
    # injected second-member exception is a negative failure path only; retry
    # below returns to the actual validator for both members.
    original_validator = admission._verify_o29_member_proof
    fail_id = pair.members[1].reservation_id
    def reject_second(proof, record, *, source, current_ledger_sha256):
        if proof.reservation_id == fail_id:
            raise ValueError("synthetic second-member evidence failure")
        return original_validator(proof, record, source=source,
            current_ledger_sha256=current_ledger_sha256)
    monkeypatch.setattr(admission, "_verify_o29_member_proof", reject_second)
    partial = book.cancel_proven_unlaunched_pair(pair)
    assert partial["status"] == "pair_cancellation_incomplete"
    assert partial["completed_member_ids"] == [pair.members[0].reservation_id]
    assert partial["pending_member_ids"] == [fail_id]
    assert partial["new_reservations_blocked_until_both_terminal"] is True
    blocked = book.reserve(request, plan=plan)
    assert blocked.status == "rejected"
    assert blocked.reasons == ("accounting_pair_incomplete",)
    mid_state = book.inspect()
    assert admission._validate_o29_pair_ledger_state(original,
        mid_state) == (pair.members[0].reservation_id,)

    monkeypatch.setattr(admission, "_verify_o29_member_proof", original_validator)
    completed = book.cancel_proven_unlaunched_pair(pair)
    assert completed["status"] == "pair_cancelled_unused"
    final = book.inspect()
    assert admission._validate_o29_pair_ledger_state(original, final) == tuple(
        member.reservation_id for member in pair.members)
    assert final["source_history"] == original["source_history"]
    assert final["claims"] == original["claims"]
    assert final["campaign_claims"] == original["campaign_claims"]
    assert set(final["events"]) - set(original["events"]) == {
        f"cancel-unused:{member.reservation_id}" for member in pair.members}
    expected_funding = dict(original_funding)
    for member in pair.members:
        for bucket, amount in original["reservations"][member.reservation_id]["funding_moves"].items():
            expected_funding[bucket] = expected_funding.get(bucket, Decimal(0)) + Decimal(amount)
        assert final["reservations"][member.reservation_id]["financial_cancellation"][
            "reservation_snapshot"] == original["reservations"][member.reservation_id]
    assert {key: Decimal(value) for key, value in final["funding_remaining"].items()} == expected_funding
    revision = final["revision"]
    replay = book.cancel_proven_unlaunched_pair(pair)
    assert replay["status"] == "pair_cancelled_unused"
    assert book.inspect()["revision"] == revision


def test_synthetic_cancellation_preserves_shared_finance_exposure_with_returned_funding(
        tmp_path, monkeypatch):
    costs = load_cost_inputs(ROOT / "tests/fixtures/f11/cost-inputs.json")
    book = _ledger(tmp_path / "ledger.json")
    book.initialize(costs)
    _reservation(book)
    proof = _proof_files(tmp_path, book)
    _synthetic_apply(monkeypatch, proof)

    before = book.inspect()
    original = before["reservations"][RID]
    from cloud_network_benchmark.financial_controls import liability
    rate = Decimal(original["financial"]["rate"])
    remaining_before = sum((Decimal(v) for v in before["funding_remaining"].values()), Decimal(0))
    before_total = Decimal(original["financial"]["gross_eur"]) + liability(remaining_before * rate)
    snapshot = {**original["financial"], "gross_eur": "0", "cash_eur": "0",
        "providers_eur": dict.fromkeys(original["financial"]["providers_eur"], "0")}
    snapshot["caps"] = {"project_eur": str(before_total), "working_eur": str(before_total),
        "protected_eur": "0", "personal_cash_eur": str(before_total),
        "run_eur": "1000", "batch_eur": "1000", "stage_eur": "1000",
        "providers_eur": dict.fromkeys(original["financial"]["providers_eur"], "1000")}
    check_shared_finances(before, snapshot, remaining_usd=remaining_before)

    result = _apply_synthetic(book, proof)
    after = book.inspect()
    remaining_after = sum((Decimal(v) for v in after["funding_remaining"].values()), Decimal(0))
    assert Decimal(result["restored_funding_usd"]) == Decimal("0.5")
    assert remaining_after == remaining_before + Decimal("0.5")
    assert check_shared_finances(after, snapshot, remaining_usd=remaining_after) is None
    assert liability(remaining_after * rate) == before_total


def test_o29_preview_gross_filter_matches_only_cancelled_unused_terminal():
    from scripts.o29_financial_preview import _counts_as_prior_gross

    assert _counts_as_prior_gross({}) is True
    assert _counts_as_prior_gross({"financial_terminal_state": "some_other_terminal"}) is True
    assert _counts_as_prior_gross({"financial_terminal_state": "cancelled_unused"}) is False


def test_real_lock_contention_blocks_cancellation(tmp_path, monkeypatch):
    costs = load_cost_inputs(ROOT / "tests/fixtures/f11/cost-inputs.json")
    book = _ledger(tmp_path / "ledger.json")
    book.initialize(costs)
    _reservation(book)
    proof = _proof_files(tmp_path, book)
    _synthetic_apply(monkeypatch, proof)
    book.lock_timeout_seconds = 0.01
    fd = os.open(proof.campaign_lock_path, os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(TimeoutError, match="owned by another process"):
            _preview_synthetic(book, proof)
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def test_cancelled_reservations_keep_fx_and_external_liability_highwater(monkeypatch):
    import cloud_network_benchmark.financial_controls as finance
    monkeypatch.setattr(finance, "validate_stored_commitment", lambda *args, **kwargs: None)
    old = {"rate": "2", "external_gross_eur": "13", "external_cash_eur": "10",
        "gross_eur": "5", "cash_eur": "5", "providers_eur": {p: "1.67" for p in ("aws", "azure", "gcp")},
        "batch_id": "old-batch", "stage_id": "old-stage"}
    state = {"scope_id": "scope", "reservations": {"cancelled": {
        "financial": old, "financial_terminal_state": "cancelled_unused",
        "reserved_cost_usd": "0", "incurred_usd": "0", "plan": {"providers": []}}}}
    snapshot = {"caps": {"project_eur": "20", "working_eur": "14.99",
        "protected_eur": "1", "personal_cash_eur": "14.99", "run_eur": "20",
        "batch_eur": "20", "stage_eur": "20", "providers_eur": {p: "20" for p in ("aws", "azure", "gcp")}},
        "rate": "1", "gross_eur": "0", "cash_eur": "0", "providers_eur": {p: "0" for p in ("aws", "azure", "gcp")},
        "external_gross_eur": "0", "external_cash_eur": "0", "batch_id": "new", "stage_id": "new"}
    with pytest.raises(FinancialError, match="financial_project_ceiling_exceeded"):
        check_shared_finances(state, snapshot, remaining_usd=Decimal("1"))
    assert snapshot["external_gross_eur"] == "13"
    assert snapshot["external_cash_eur"] == "10"


def test_cancellation_rejects_hash_mismatch_partial_coverage_and_active_creation(tmp_path, monkeypatch):
    costs = load_cost_inputs(ROOT / "tests/fixtures/f11/cost-inputs.json")
    book = _ledger(tmp_path / "ledger.json")
    book.initialize(costs)
    _reservation(book)
    proof = _proof_files(tmp_path, book)
    _synthetic_apply(monkeypatch, proof)
    with pytest.raises(ValueError, match="hash mismatch"):
        book._cancel_proven_unlaunched(proof.__class__(**{**proof.__dict__, "recovery_sha256": "0" * 64}), preview=False, _prevalidated_evidence=_synthetic_validated_evidence(proof))
    broken = json.loads(Path(proof.recovery_path).read_text())
    broken["providers"].pop()
    import cloud_network_benchmark.admission as admission
    with pytest.raises(ValueError, match="lock-binding provider rows"):
        admission._cancellation_lock_paths(broken, STAGE, "V-S1")

    monkeypatch.undo()
    proof = _proof_files(tmp_path, book)
    with pytest.raises(ValueError, match="pinned production source identity"):
        book.preview_proven_unlaunched(proof.__class__(**{**proof.__dict__, "source_tree": "0" * 40}))

    # Restore the valid recovery artifact, then make the reservation claim active.
    _synthetic_apply(monkeypatch, proof)
    proof = _proof_files(tmp_path, book)
    state = book._read()
    state["reservations"][RID]["creation_claims"] = ["aws"]
    book._write(state)
    proof = proof.__class__(**{**proof.__dict__,
        "expected_ledger_sha256": hashlib.sha256(book.path.read_bytes()).hexdigest()})
    with pytest.raises(ValueError, match="lifecycle, creation, cleanup"):
        _apply_synthetic(book, proof)


def test_positive_later_billing_reinstates_conservative_hold_and_blocks_new_work(tmp_path, monkeypatch):
    costs = load_cost_inputs(ROOT / "tests/fixtures/f11/cost-inputs.json")
    book = _ledger(tmp_path / "ledger.json")
    book.initialize(costs)
    _reservation(book)
    proof = _proof_files(tmp_path, book)
    _synthetic_apply(monkeypatch, proof)
    _apply_synthetic(book, proof)
    book.reconcile(Reconciliation("later-charge", RID, Provider.AWS,
        hashlib.sha256(b"later provider billing evidence").hexdigest(), incurred_usd=Decimal("0.10"),
        actual=True, cleanup_verified_absent=True, billable_resources_present=False,
        occurred_at=datetime(2026, 11, 23, 1, tzinfo=timezone.utc),
        source_path="synthetic/later-billing.json", absence_evidence_id="absence-later",
        absent_resource_ids=("aws:vm-a", "aws:vm-b", "aws:expiry-support")))
    state = book.inspect()
    assert state["reservations"][RID]["financial_terminal_state"] == "contradicted"
    assert state["reservations"][RID]["financial_cancellation"]["status"] == "contradicted"
    assert RID in state["budget_blocked"]


def test_unknown_later_cleanup_reinstates_hold_and_blocks_reserve(tmp_path, monkeypatch):
    costs = load_cost_inputs(ROOT / "tests/fixtures/f11/cost-inputs.json")
    book = _ledger(tmp_path / "ledger.json")
    book.initialize(costs)
    request, plan = _reservation(book)
    proof = _proof_files(tmp_path, book)
    _synthetic_apply(monkeypatch, proof)
    _apply_synthetic(book, proof)
    book.reconcile(Reconciliation("later-unknown-cleanup", RID, Provider.AWS,
        hashlib.sha256(b"later cleanup status").hexdigest(), incurred_usd=None,
        actual=False, cleanup_verified_absent=False, billable_resources_present=None,
        cleanup_status_reported=True,
        occurred_at=datetime(2026, 11, 23, 2, tzinfo=timezone.utc),
        source_path="synthetic/later-cleanup.json"))
    state = book.inspect()
    assert state["reservations"][RID]["financial_terminal_state"] == "contradicted"
    assert state["reservations"][RID]["released_usd"] == "0"
    assert RID in state["budget_blocked"]
    decision = book.reserve(request, plan=plan)
    assert decision.status == "rejected"
    assert "budget_exhausted" in decision.reasons


def test_cancellation_rejects_any_nonzero_billing_or_transfer_debit(tmp_path, monkeypatch):
    costs = load_cost_inputs(ROOT / "tests/fixtures/f11/cost-inputs.json")
    book = _ledger(tmp_path / "ledger.json")
    book.initialize(costs)
    _reservation(book)
    state = book._read()
    rec = state["reservations"][RID]
    rec["provider_billing"]["aws"]["estimate_usd"] = "0.01"
    book._write(state)
    proof = _proof_files(tmp_path, book)
    _synthetic_apply(monkeypatch, proof)
    with pytest.raises(ValueError, match="billing evidence is nonzero"):
        _preview_synthetic(book, proof)

    state = book._read()
    rec = state["reservations"][RID]
    rec["provider_billing"]["aws"]["estimate_usd"] = None
    rec["result_transfer"] = {"aws": {"debited_bytes": 1,
        "attempts": {"synthetic-attempt": 1}}}
    book._write(state)
    proof = _proof_files(tmp_path, book)
    with pytest.raises(ValueError, match="result-transfer activity"):
        _preview_synthetic(book, proof)

