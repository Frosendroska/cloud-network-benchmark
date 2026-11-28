from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from decimal import Decimal

import pytest

from cloud_network_benchmark.v2_precreation_pair import (
    PAIR,
    apply_v2_precreation_pair_reuse,
    preview_v2_precreation_pair,
)


LEDGER = os.environ.get("CNB_V2_CLOSED_LEDGER")
STRICT_NATIVE_LEDGER = os.environ.get("CNB_V2_STRICT_NATIVE_LEDGER")
SYNTHETIC_DECISION_SHA256 = hashlib.sha256(
    b"cnb-test-only-v2-precreation-pair-reuse-decision-v1"
).hexdigest()
pytestmark = pytest.mark.skipif(not LEDGER, reason="closed immutable ledger input not supplied")


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _logs() -> dict[str, str]:
    return {row["scenario"]: row["stage_log_sha256"] for row in PAIR}


def _private_copy(source: str, directory: Path, *, full_ledger: bool = False) -> Path:
    from cloud_network_benchmark.admission import BudgetLedger, load_cost_inputs
    from datetime import datetime, timezone
    candidate = directory / "ledger.json"
    candidate.parent.mkdir(parents=True, exist_ok=True)
    bootstrap = load_cost_inputs(Path(__file__).parents[1] / "fixtures/f11/cost-inputs.json")
    book = BudgetLedger(candidate, scope_id="thesis-primary",
        utc_now=lambda: datetime.now(timezone.utc), monotonic_now=lambda: 0.0,
        controller_session_id="v2-pair-temp-fixture")
    book.initialize(bootstrap)
    raw = Path(source).read_bytes()
    fd = book._lock()
    try:
        temp = candidate.with_name(candidate.name + ".install")
        with temp.open("wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        temp.chmod(0o600)
        os.replace(temp, candidate)
        candidate.chmod(0o600)
    finally:
        from cloud_network_benchmark.admission import _release_ledger_lock
        _release_ledger_lock(fd)
    return candidate


def _allow_stale_nonpair_financial_bindings(monkeypatch: pytest.MonkeyPatch) -> None:
    """Permit the closed source's unrelated stale bindings in this TEMP-only test."""
    from cloud_network_benchmark import admission
    from cloud_network_benchmark.financial_controls import FinancialError

    original = admission.validate_stored_commitment
    pair_ids = {member["reservation_id"] for member in PAIR}

    def validate(record, **kwargs):
        try:
            return original(record, **kwargs)
        except FinancialError:
            if record.get("reservation_id") not in pair_ids:
                return None
            raise

    monkeypatch.setattr(admission, "validate_stored_commitment", validate)


def _inject_synthetic_decision_pin(monkeypatch: pytest.MonkeyPatch) -> None:
    from cloud_network_benchmark import v2_precreation_pair
    monkeypatch.setattr(v2_precreation_pair, "_DECISION_SHA256", SYNTHETIC_DECISION_SHA256)


def test_closed_ledger_preview_is_exact_read_only_and_pending(tmp_path: Path) -> None:
    candidate = tmp_path / "ledger.json"
    shutil.copyfile(LEDGER, candidate)
    before_bytes = candidate.read_bytes()
    before = json.loads(before_bytes)
    expected = _digest(candidate)

    result = preview_v2_precreation_pair(candidate, expected_ledger_sha256=expected,
                                         stage_log_sha256=_logs())

    assert result.revision == before["revision"]
    assert result.revision in {990, 991}
    assert result.reservation_ids == tuple(item["reservation_id"] for item in PAIR)
    assert str(result.reserved_ceiling_usd) == "15.1172"
    assert str(result.reusable_by_bucket_usd["primary"]) == "11.628330266525296171428572"
    assert str(result.reusable_by_bucket_usd["uncertainty"]) == "3.488499079957588851428572"
    assert set(map(str, result.net_funding_delta_usd.values())) == {"0"}
    assert result.equal_pair_additional_funding_usd == 0
    assert result.actual_billing_final is False
    assert result.status == "review_only_pending_decision"
    assert candidate.read_bytes() == before_bytes
    assert _digest(candidate) == expected

    with pytest.raises(PermissionError, match="decision is not pinned"):
        apply_v2_precreation_pair_reuse(candidate, expected_ledger_sha256=expected,
            stage_log_sha256=_logs())


def test_closed_ledger_preview_rejects_stale_or_changed_receipt(tmp_path: Path) -> None:
    candidate = tmp_path / "ledger.json"
    shutil.copyfile(LEDGER, candidate)
    fresh_hash = _digest(candidate)
    with pytest.raises(ValueError, match="stale ledger hash"):
        preview_v2_precreation_pair(candidate, expected_ledger_sha256="0" * 64,
                                    stage_log_sha256=_logs())

    payload = json.loads(candidate.read_bytes())
    event_id = next(key for key in payload["events"]
                    if key.startswith("precreation-absence-f518873580347def3f7033ac099a5178-aws-"))
    payload["events"][event_id]["payload"]["source_sha256"] = "0" * 64
    candidate.write_text(json.dumps(payload, sort_keys=True))
    with pytest.raises(ValueError, match="receipt does not match"):
        preview_v2_precreation_pair(candidate, expected_ledger_sha256=_digest(candidate),
                                    stage_log_sha256=_logs())
    assert fresh_hash != _digest(candidate)


def test_closed_ledger_preview_rejects_stage_log_or_row_drift(tmp_path: Path) -> None:
    candidate = tmp_path / "ledger.json"
    shutil.copyfile(LEDGER, candidate)
    with pytest.raises(ValueError, match="stage-log hashes"):
        preview_v2_precreation_pair(candidate, expected_ledger_sha256=_digest(candidate),
                                    stage_log_sha256={"S1": "0" * 64, "S3": _logs()["S3"]})

    payload = json.loads(candidate.read_bytes())
    payload["reservations"][PAIR[0]["reservation_id"]]["reserved_cost_usd"] = "7.5587"
    candidate.write_text(json.dumps(payload, sort_keys=True))
    with pytest.raises(ValueError, match="no longer eligible"):
        preview_v2_precreation_pair(candidate, expected_ledger_sha256=_digest(candidate),
                                    stage_log_sha256=_logs())


@pytest.mark.parametrize("mutate", [
    lambda row: row.update(creation_claims=["aws"], creation_quote_checked_at={
        "aws": row["evidence"]["cap_started_at"]["value"]}),
    lambda row: row.update(released_usd="1"),
    lambda row: row.update(financial_terminal_state="released"),
])
def test_creation_or_release_evidence_rejected_by_preview_and_mutation(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mutate) -> None:
    _allow_stale_nonpair_financial_bindings(monkeypatch)
    candidate = _private_copy(LEDGER, tmp_path)
    before = json.loads(candidate.read_bytes())
    mutate(before["reservations"][PAIR[0]["reservation_id"]])
    candidate.write_text(json.dumps(before, sort_keys=True, separators=(",", ":")))
    candidate.chmod(0o600)
    changed = candidate.read_bytes()
    digest = _digest(candidate)
    with pytest.raises(ValueError, match="creation evidence or a prior release"):
        preview_v2_precreation_pair(candidate, expected_ledger_sha256=digest,
                                    stage_log_sha256=_logs())
    _inject_synthetic_decision_pin(monkeypatch)
    with pytest.raises(ValueError, match="creation evidence or a prior release"):
        apply_v2_precreation_pair_reuse(candidate, expected_ledger_sha256=digest,
            stage_log_sha256=_logs(), decision_sha256=SYNTHETIC_DECISION_SHA256)
    assert candidate.read_bytes() == changed


def test_synthetic_decision_restores_exact_pair_atomically_and_replays(tmp_path: Path,
                                                                      monkeypatch: pytest.MonkeyPatch) -> None:
    _allow_stale_nonpair_financial_bindings(monkeypatch)
    original_hash = _digest(Path(LEDGER))
    with pytest.raises(PermissionError, match="decision is not pinned"):
        apply_v2_precreation_pair_reuse(LEDGER, expected_ledger_sha256=original_hash,
            stage_log_sha256=_logs(), decision_sha256=SYNTHETIC_DECISION_SHA256)
    assert _digest(Path(LEDGER)) == original_hash

    candidate = _private_copy(LEDGER, tmp_path, full_ledger=True)
    before_bytes = candidate.read_bytes()
    before = json.loads(before_bytes)
    old_hash = _digest(candidate)

    with pytest.raises(PermissionError, match="decision is not pinned"):
        apply_v2_precreation_pair_reuse(candidate, expected_ledger_sha256=old_hash,
            stage_log_sha256=_logs())

    _inject_synthetic_decision_pin(monkeypatch)
    result = apply_v2_precreation_pair_reuse(candidate, expected_ledger_sha256=old_hash,
        stage_log_sha256=_logs(), decision_sha256=SYNTHETIC_DECISION_SHA256)
    after_bytes = candidate.read_bytes()
    after = json.loads(after_bytes)
    assert result["status"] == "pair_cancelled_unused"
    assert result["idempotent_replay"] is False
    assert after["revision"] == before["revision"] + 1
    assert set(after["events"]) - set(before["events"]) == set(result["event_ids"])
    assert all(after["events"][event_id]["digest"] == hashlib.sha256(
        json.dumps(after["events"][event_id]["payload"], sort_keys=True).encode()).hexdigest()
        for event_id in result["event_ids"])
    assert all(after["events"][key] == value for key, value in before["events"].items())
    assert after["claims"] == before["claims"]
    assert after["campaign_claims"] == before["campaign_claims"]
    assert after["source_history"] == before["source_history"]
    assert after["cleanup_open"] == before["cleanup_open"]
    assert after["cleanup_blocked"] == before["cleanup_blocked"]
    assert {k: v for k, v in after["reservations"].items()
            if k not in {member["reservation_id"] for member in PAIR}} == {
                k: v for k, v in before["reservations"].items()
                if k not in {member["reservation_id"] for member in PAIR}}
    for member in PAIR:
        rid = member["reservation_id"]
        row = after["reservations"][rid]
        assert row["financial_cancellation"]["reservation_snapshot"] == before["reservations"][rid]
        assert row["financial_terminal_state"] == "cancelled_unused"
        assert row["provider_billing"] == before["reservations"][rid]["provider_billing"]
        assert row["financial_cancellation"]["restored_funding_by_bucket"] == before["reservations"][rid]["funding_moves"]
    for bucket in ("primary", "uncertainty", "tax"):
        restored = sum((Decimal(before["reservations"][m["reservation_id"]]["funding_moves"][bucket])
                        for m in PAIR), Decimal(0))
        assert Decimal(after["funding_remaining"][bucket]) == Decimal(before["funding_remaining"][bucket]) + restored
        # A subsequent equal-pair reserve consumes these exact restored amounts,
        # yielding zero net funding additions and the original free balance.
        assert Decimal(after["funding_remaining"][bucket]) - restored == Decimal(before["funding_remaining"][bucket])
    assert after["funding_remaining"]["tax"] == before["funding_remaining"]["tax"]

    post_hash = _digest(candidate)
    replay = apply_v2_precreation_pair_reuse(candidate, expected_ledger_sha256=post_hash,
        stage_log_sha256=_logs(), decision_sha256=SYNTHETIC_DECISION_SHA256)
    assert replay["idempotent_replay"] is True
    assert candidate.read_bytes() == after_bytes

    tampered_dir = tmp_path / "tampered"
    tampered_dir.mkdir()
    tampered = tampered_dir / "ledger.json"
    shutil.copyfile(candidate, tampered)
    tampered.chmod(0o600)
    shutil.copyfile(candidate.with_name(candidate.name + ".lock"),
                    tampered.with_name(tampered.name + ".lock"))
    tampered.with_name(tampered.name + ".lock").chmod(0o600)
    tampered_state = json.loads(tampered.read_bytes())
    unrelated_id = next(rid for rid in tampered_state["reservations"]
                        if rid not in {member["reservation_id"] for member in PAIR})
    tampered_state["reservations"][unrelated_id]["test_marker"] = "changed-after-transaction"
    tampered.write_text(json.dumps(tampered_state, sort_keys=True, separators=(",", ":")))
    tampered.chmod(0o600)
    with pytest.raises(ValueError, match="rows, claims, or history changed"):
        apply_v2_precreation_pair_reuse(tampered, expected_ledger_sha256=_digest(tampered),
            stage_log_sha256=_logs(), decision_sha256=SYNTHETIC_DECISION_SHA256)
    assert json.loads(tampered.read_bytes())["reservations"][unrelated_id]["test_marker"] == "changed-after-transaction"

    with pytest.raises(ValueError, match="changed"):
        apply_v2_precreation_pair_reuse(candidate, expected_ledger_sha256=old_hash,
            stage_log_sha256=_logs(), decision_sha256=SYNTHETIC_DECISION_SHA256)
    assert candidate.read_bytes() == after_bytes


def test_concurrent_pair_apply_has_one_winner(tmp_path: Path,
                                              monkeypatch: pytest.MonkeyPatch) -> None:
    _allow_stale_nonpair_financial_bindings(monkeypatch)
    candidate = _private_copy(LEDGER, tmp_path)
    initial_hash = _digest(candidate)
    _inject_synthetic_decision_pin(monkeypatch)

    def apply():
        return apply_v2_precreation_pair_reuse(candidate,
            expected_ledger_sha256=initial_hash, stage_log_sha256=_logs(),
            decision_sha256=SYNTHETIC_DECISION_SHA256)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [pool.submit(apply) for _ in range(2)]
        outcomes = []
        for future in results:
            try:
                outcomes.append(future.result())
            except ValueError as exc:
                outcomes.append(exc)
    assert sum(isinstance(value, dict) and not value["idempotent_replay"] for value in outcomes) == 1
    assert sum(isinstance(value, ValueError) for value in outcomes) == 1


@pytest.mark.skipif(not STRICT_NATIVE_LEDGER,
                    reason="strict native ledger input not supplied")
def test_native_strict_full_ledger_temp_transaction(tmp_path: Path,
                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    """Native handoff check: no financial validator monkeypatch is used here."""
    from cloud_network_benchmark import admission

    original = Path(STRICT_NATIVE_LEDGER)
    original_bytes = original.read_bytes()
    candidate = _private_copy(str(original), tmp_path, full_ledger=True)
    before = json.loads(candidate.read_bytes())
    before_hash = _digest(candidate)
    _inject_synthetic_decision_pin(monkeypatch)
    result = apply_v2_precreation_pair_reuse(candidate,
        expected_ledger_sha256=before_hash, stage_log_sha256=_logs(),
        decision_sha256=SYNTHETIC_DECISION_SHA256)
    assert result["idempotent_replay"] is False
    current = admission.BudgetLedger(candidate, scope_id="thesis-primary",
        utc_now=lambda: datetime.now(timezone.utc),
        monotonic_now=lambda: 0.0, controller_session_id="strict-native-temp-check")._read()
    assert current["revision"] == before["revision"] + 1
    assert all(current["reservations"][member["reservation_id"]]["financial_terminal_state"]
               == "cancelled_unused" for member in PAIR)
    assert original.read_bytes() == original_bytes
