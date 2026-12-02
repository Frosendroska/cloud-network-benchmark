"""Fail-closed review guard for the Nov. 23 v2 precreation S1/S3 pair.

Mutation is gated by the separately reviewed, hash-pinned accounting decision
record; all ledger application remains an explicit caller action.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
import hashlib
import json
from pathlib import Path
from typing import Any, Mapping


PAIR = (
    {
        "scenario": "S1",
        "reservation_id": "eb6bc02720030601eeb22ac6363153be",
        "campaign_id": "20261123T011615Z-exp-903-1f35dc17",
        "stage_log_sha256": "2e1b6750e16c942d7bcbbde61c3cb8a479605d63f38895d8d4adb4bf70c27f51",
        "receipts": {
            "aws": "8049b2ec1e0f603a7f37519f3d5a207b888c0d93778f86fc7e77d0cded64fa61",
            "azure": "7e1b94d5a4d2b05a96471959c19252e1d8929db7e48a24a3022d86922f8be3c4",
            "gcp": "c10a0da2bbea9c45a8f74016df657e134794b03c2c3a5243133b1ce67612df5b",
        },
    },
    {
        "scenario": "S3",
        "reservation_id": "675b3f52b9478ad768d3bf6e4c363a70",
        "campaign_id": "20261123T011615Z-exp-003-8e200fa0",
        "stage_log_sha256": "8a69dc7b990b210957c6e88cf5e48f617ec348f42b26364ca70d14797f25ad71",
        "receipts": {
            "aws": "fbc27ab3e04317cc4f2e8ced2eeda9244d001cec549cd198195eb52bad060c5f",
            "azure": "680440fa0f6ca63ab0bde02271db0d26f7157807857899937852c9fe24608064",
            "gcp": "68faf4aa6dfc0ca98595348467a2fd2f2d5fcfca0f61f4f7c1abd69d99ae4b31",
        },
    },
)
SOURCE_REVISION = "6cff50b0"
# The public source contains synthetic values in place of private evidence pins.
# Historical evidence still has to satisfy the original digest and identity checks.
SOURCE_REVISION_FULL = "6cff50b030e25da129f9fdeb4a43086a8ac7a55d"
STAGE_ID = "acceptance-20261123T011614Z-2198777b"
_ALLOCATIONS = {
    "primary": Decimal("5.814165133262648085714286"),
    "uncertainty": Decimal("1.744249539978794425714286"),
    "tax": Decimal("0"),
}
_RESERVED_COST_USD = Decimal("7.5586")
_DECISION_SHA256: str | None = (
    "021a9ee1513d7b2ee537e9a2e5bcc9c90d68f74dd0a24bafa885f14595aa6924"
)


@dataclass(frozen=True)
class PairReusePreview:
    ledger_sha256: str
    revision: int
    reservation_ids: tuple[str, str]
    reserved_ceiling_usd: Decimal
    reusable_by_bucket_usd: Mapping[str, Decimal]
    net_funding_delta_usd: Mapping[str, Decimal]
    equal_pair_additional_funding_usd: Decimal
    actual_billing_final: bool
    status: str = "review_only_pending_decision"


def _read_ledger(path: Path, expected_sha256: str) -> tuple[dict[str, Any], str]:
    raw = path.read_bytes()
    actual = hashlib.sha256(raw).hexdigest()
    if actual != expected_sha256:
        raise ValueError("stale ledger hash")
    try:
        state = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("ledger JSON is invalid") from exc
    if not isinstance(state, dict) or state.get("scope_id") != "thesis-primary":
        raise ValueError("ledger scope mismatch")
    return state, actual


def _stable_sha256(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def preview_v2_precreation_pair(ledger_path: str | Path, *,
                                expected_ledger_sha256: str,
                                stage_log_sha256: Mapping[str, str]) -> PairReusePreview:
    """Validate the exact two original rows and return a non-mutating reuse delta.

    The stage-log hashes are compared with their immutable, independently
    verified source pins. Receipt hashes/outcomes are additionally checked
    against the source_sha256 and outcome fields already embedded in ledger
    events. This function performs no file writes or provider operations.
    """
    path = Path(ledger_path)
    state, digest = _read_ledger(path, expected_ledger_sha256)
    if stage_log_sha256 != {row["scenario"]: row["stage_log_sha256"] for row in PAIR}:
        raise ValueError("original stage-log hashes differ from the exact v2 pair pins")
    reservations = state.get("reservations")
    events = state.get("events")
    if not isinstance(reservations, dict) or not isinstance(events, dict):
        raise ValueError("ledger reservation/event maps are malformed")

    bill_final = False
    for member in PAIR:
        rid = member["reservation_id"]
        row = reservations.get(rid)
        if not isinstance(row, dict):
            raise ValueError(f"required v2 reservation is missing: {rid}")
        req = row.get("request", {})
        fin = row.get("financial", {})
        runtime = fin.get("binding", {}).get("runtime", {})
        billing = row.get("provider_billing", {})
        # The six precreation absence receipts only justify retiring a hold
        # when no creation/expiry action or earlier terminal release occurred.
        # Fail closed on legacy and partially populated release fields too.
        released = row.get("released_usd") or "0"
        released_buckets = row.get("released_by_bucket") or {}
        try:
            has_release = Decimal(str(released)) != 0
            if not isinstance(released_buckets, dict):
                has_release = True
            else:
                has_release = has_release or any(Decimal(str(value)) != 0
                                                 for value in released_buckets.values())
        except Exception:
            has_release = True
        if (row.get("creation_claims") or row.get("creation_quote_checked_at")
                or row.get("expiry_fingerprint") or row.get("expiry_registered")
                or row.get("financial_terminal_state") is not None
                or row.get("terminal_released") is True or has_release):
            raise ValueError(f"v2 reservation has creation evidence or a prior release: {rid}")
        if (req.get("campaign_id") != member["campaign_id"]
                or req.get("selected_providers") != ["aws", "azure", "gcp"]
                or fin.get("scope_id") != "thesis-primary"
                or fin.get("stage_id") != "fixed-pre-day-v1"
                or runtime.get("implementation_revision") != SOURCE_REVISION_FULL
                or runtime.get("initialized_revisions") != [SOURCE_REVISION_FULL]
                or Decimal(str(row.get("reserved_cost_usd"))) != _RESERVED_COST_USD
                or Decimal(str(row.get("incurred_usd", "0"))) != 0
                or row.get("financial_cancellation") is not None
                or row.get("cleanup_open") is not False
                or row.get("lifecycle_terminal") is not True):
            raise ValueError(f"v2 reservation is no longer eligible: {rid}")
        if not isinstance(billing, dict) or set(billing) != {"aws", "azure", "gcp"}:
            raise ValueError(f"provider billing map is incomplete: {rid}")
        for provider, receipt_sha in member["receipts"].items():
            event_id = f"precreation-absence-{rid}-{provider}-{receipt_sha[:16]}"
            event = events.get(event_id)
            payload = event.get("payload") if isinstance(event, dict) else None
            scenario_path = "V-S1" if member["scenario"] == "S1" else "V-S3"
            original_source_path = (
                "/etc/cloud-network-benchmark/unbound-evidence/unbound-case/"
                "operator-case/state-6cff50b0/"
                f"{STAGE_ID}/{scenario_path}/f09-cleanup/precreation-receipts/"
                f"{rid}-{provider}-precreation-absence-{receipt_sha[:16]}.json"
            )
            if (not isinstance(payload, dict)
                    or payload.get("reservation_id") != rid
                    or payload.get("provider") != provider
                    or payload.get("source_path") != original_source_path
                    or payload.get("source_sha256") != receipt_sha
                    or payload.get("actual") is not False
                    or payload.get("billable_resources_present") is not False
                    or payload.get("cleanup_verified_absent") is not True
                    or payload.get("billing_final") is not False
                    or payload.get("incurred_usd") is not None):
                raise ValueError(f"original {provider} precreation receipt does not match: {rid}")
            bill = billing.get(provider, {})
            if (not isinstance(bill, dict) or bill.get("final") is not False
                    or bill.get("actual_usd") is not None
                    or bill.get("estimate_usd") is not None):
                raise ValueError(f"billing must be reconciled before reuse: {rid}/{provider}")
            bill_final = bill_final or bool(bill.get("final"))
        if row.get("funding_moves") != {k: str(v) for k, v in _ALLOCATIONS.items()}:
            raise ValueError(f"original funding allocation differs: {rid}")

    buckets = state.get("funding_remaining")
    if not isinstance(buckets, dict):
        raise ValueError("funding buckets are missing")
    current_by_bucket = {name: Decimal(str(buckets.get(name, "0"))) for name in _ALLOCATIONS}
    total_alloc = {name: value * 2 for name, value in _ALLOCATIONS.items()}
    if any(value < 0 for value in current_by_bucket.values()):
        raise ValueError("funding bucket balance is negative")
    # Restoration followed by exactly one equal-pair consumption is net zero.
    net = {name: Decimal("0") for name in _ALLOCATIONS}
    return PairReusePreview(
        ledger_sha256=digest,
        revision=int(state.get("revision", -1)),
        reservation_ids=tuple(m["reservation_id"] for m in PAIR),
        reserved_ceiling_usd=_RESERVED_COST_USD * 2,
        reusable_by_bucket_usd=total_alloc,
        net_funding_delta_usd=net,
        equal_pair_additional_funding_usd=Decimal("0"),
        actual_billing_final=bill_final,
    )


def apply_v2_precreation_pair_reuse(ledger_path: str | Path, *,
                                    expected_ledger_sha256: str,
                                    stage_log_sha256: Mapping[str, str],
                                    decision_sha256: str | None = None) -> Mapping[str, Any]:
    """Atomically retire the exact unused pair and restore its original funding.

    Production application is disabled until ``_DECISION_SHA256`` is populated
    by a separately reviewed source change. Tests may inject a synthetic pin by
    monkeypatching this module variable in their process; there is no runtime
    test-only authorization parameter.
    """
    path = Path(ledger_path).resolve()
    if _DECISION_SHA256 is None or decision_sha256 != _DECISION_SHA256:
        raise PermissionError("v2 pair mutation disabled: exact accounting decision is not pinned")

    from . import admission as admission_module
    from datetime import datetime, timezone
    import fcntl
    import os

    book_type = admission_module.BudgetLedger
    release_lock = getattr(admission_module, "_release_ledger_lock", None)
    if release_lock is None:
        def release_lock(fd: int) -> None:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    book = book_type(path, scope_id="thesis-primary",
        utc_now=lambda: datetime.now(timezone.utc), monotonic_now=lambda: 0.0,
        controller_session_id="v2-pair-reuse-accounting")
    fd = book._lock()
    try:
        state = book._read()
        current_digest = _sha256_bytes(path.read_bytes())
        if current_digest != expected_ledger_sha256:
            raise ValueError("ledger snapshot changed; refresh exact v2 pair evidence")
        reservation_ids = tuple(member["reservation_id"] for member in PAIR)
        event_ids = [f"cancel-unused:{rid}" for rid in reservation_ids]
        prior = [state["events"].get(event_id) for event_id in event_ids]
        if any(item is not None for item in prior):
            if not all(item is not None for item in prior):
                raise ValueError("partial v2 pair cancellation history is invalid")
            payloads = [item.get("payload", {}) for item in prior]
            decision_used = _DECISION_SHA256
            expected_proofs = {member["reservation_id"]: member for member in PAIR}
            expected_preserved = payloads[0].get("preserved_state_sha256")
            if not isinstance(expected_preserved, dict):
                raise ValueError("existing v2 transaction lacks preservation fingerprints")
            pair_id_set = set(reservation_ids)
            observed_preserved = {
                "reservations": _stable_sha256({k: v for k, v in state["reservations"].items()
                                                  if k not in pair_id_set}),
                "claims": _stable_sha256(state.get("claims", {})),
                "campaign_claims": _stable_sha256(state.get("campaign_claims", {})),
                "source_history": _stable_sha256(state.get("source_history", [])),
                "events": _stable_sha256({k: v for k, v in state["events"].items()
                                           if k not in event_ids}),
                "cleanup_open": _stable_sha256(state.get("cleanup_open", [])),
                "cleanup_blocked": _stable_sha256(state.get("cleanup_blocked", [])),
            }
            if observed_preserved != expected_preserved:
                raise ValueError("post-transaction rows, claims, or history changed")
            expected_funding = payloads[0].get("funding_after")
            if not isinstance(expected_funding, dict) or state.get("funding_remaining") != expected_funding:
                raise ValueError("post-transaction funding differs from the exact restored pair")
            if state.get("revision") != payloads[0].get("source_ledger_revision", -1) + 1:
                raise ValueError("post-transaction ledger revision differs from the atomic pair write")
            for event_id, item, payload in zip(event_ids, prior, payloads):
                rid = payload.get("reservation_id")
                member = expected_proofs.get(rid)
                expected_payload_hash = hashlib.sha256(json.dumps(
                    payload, sort_keys=True).encode()).hexdigest()
                row = state["reservations"].get(rid, {})
                cancellation = row.get("financial_cancellation", {})
                if (member is None or item.get("digest") != expected_payload_hash
                        or payload.get("decision_sha256") != decision_used
                        or payload.get("transaction_type") != "v2_precreation_pair_reuse"
                        or payload.get("receipt_sha256s") != member["receipts"]
                        or payload.get("stage_log_sha256") != member["stage_log_sha256"]
                        or payload.get("preserved_state_sha256") != expected_preserved
                        or payload.get("funding_after") != expected_funding
                        or cancellation.get("event_id") != event_id
                        or cancellation.get("proof_sha256") != payload.get("proof_sha256")):
                    raise ValueError("existing v2 pair transaction conflicts with this decision")
            if any(payload.get("source_ledger_sha256") != payloads[0].get("source_ledger_sha256")
                   for payload in payloads):
                raise ValueError("existing v2 pair transaction conflicts with this decision")
            return {"status": "pair_cancelled_unused", "event_ids": event_ids,
                    "revision": state["revision"], "idempotent_replay": True}

        preview = preview_v2_precreation_pair(path,
            expected_ledger_sha256=expected_ledger_sha256,
            stage_log_sha256=stage_log_sha256)

        reservations = state["reservations"]
        pair_id_set = set(preview.reservation_ids)
        preserved = {
            "reservations": _stable_sha256({k: v for k, v in reservations.items() if k not in pair_id_set}),
            "claims": _stable_sha256(state.get("claims", {})),
            "campaign_claims": _stable_sha256(state.get("campaign_claims", {})),
            "source_history": _stable_sha256(state.get("source_history", [])),
            "events": _stable_sha256({k: v for k, v in state["events"].items() if k not in event_ids}),
            "cleanup_open": _stable_sha256(state.get("cleanup_open", [])),
            "cleanup_blocked": _stable_sha256(state.get("cleanup_blocked", [])),
        }
        funding_after = dict(state["funding_remaining"])
        for member in PAIR:
            for bucket, amount in state["reservations"][member["reservation_id"]].get("funding_moves", {}).items():
                amount_decimal = Decimal(str(amount))
                if amount_decimal:
                    funding_after[bucket] = str(Decimal(funding_after.get(bucket, "0")) + amount_decimal)
        snapshots = {rid: json.loads(json.dumps(reservations[rid])) for rid in preview.reservation_ids}
        for member in PAIR:
            rid = member["reservation_id"]
            row = reservations[rid]
            allocations = {bucket: Decimal(str(value)) for bucket, value in row["funding_moves"].items()}
            for bucket, amount in allocations.items():
                if amount:
                    state["funding_remaining"][bucket] = str(
                        Decimal(str(state["funding_remaining"].get(bucket, "0"))) + amount)
            snapshot = snapshots[rid]
            snapshot_digest = hashlib.sha256(json.dumps(
                snapshot, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
            restoration = {key: str(value) for key, value in sorted(allocations.items())}
            event_id = f"cancel-unused:{rid}"
            evidence_payload = {
                "proof_type": "v2_precreation_absence_pair_v1",
                "source_revision": SOURCE_REVISION,
                "stage_id": STAGE_ID,
                "scenario": member["scenario"],
                "stage_log_sha256": member["stage_log_sha256"],
                "receipt_sha256s": dict(member["receipts"]),
                "verified_evidence": {"artifacts": [
                    {"kind": "stage_log", "path": (
                        "/etc/cloud-network-benchmark/unbound-evidence/unbound-case/"
                        f"operator-case/state-6cff50b0/{STAGE_ID}/"
                        f"V-{member['scenario']}.log"),
                     "sha256": member["stage_log_sha256"]},
                    *[{
                        "kind": f"{provider}_precreation_absence_receipt",
                        "path": (
                            "/etc/cloud-network-benchmark/unbound-evidence/unbound-case/"
                            f"operator-case/state-6cff50b0/{STAGE_ID}/"
                            f"V-{member['scenario']}/f09-cleanup/precreation-receipts/"
                            f"{rid}-{provider}-precreation-absence-{receipt_sha[:16]}.json"),
                        "sha256": receipt_sha,
                    } for provider, receipt_sha in sorted(member["receipts"].items())]
                ]},
            }
            proof_sha256 = hashlib.sha256(json.dumps(evidence_payload, sort_keys=True).encode()).hexdigest()
            cancellation = {
                "status": "cancelled_unused",
                "event_id": event_id,
                "proof_sha256": proof_sha256,
                "proof": evidence_payload,
                "reservation_snapshot_sha256": snapshot_digest,
                "reservation_snapshot": snapshot,
                "prior_released_usd": str(Decimal(str(row.get("released_usd", "0") or "0"))),
                "prior_released_by_bucket": dict(row.get("released_by_bucket", {})),
                "prior_released_by_bucket_present": "released_by_bucket" in row,
                "restored_funding_by_bucket": restoration,
                "restored_funding_usd": str(sum(allocations.values(), Decimal("0"))),
            }
            row["released_by_bucket"] = {
                bucket: str(Decimal(str(row.get("released_by_bucket", {}).get(bucket, "0"))) + amount)
                for bucket, amount in allocations.items()
            }
            row["released_usd"] = str(Decimal(str(row.get("released_usd", "0") or "0"))
                                       + Decimal(str(row["reserved_cost_usd"])))
            row["financial_terminal_state"] = "cancelled_unused"
            row["financial_cancellation"] = cancellation
            payload = {
                "event_type": "cancelled_unused",
                "transaction_type": "v2_precreation_pair_reuse",
                "reservation_id": rid,
                "decision_sha256": _DECISION_SHA256,
                "source_ledger_sha256": current_digest,
                "proof_sha256": proof_sha256,
                "reservation_snapshot_sha256": snapshot_digest,
                "restored_funding_by_bucket": restoration,
                "retired_reserved_cost_usd": str(Decimal(str(row["reserved_cost_usd"]))),
                "receipt_sha256s": dict(member["receipts"]),
                "stage_log_sha256": member["stage_log_sha256"],
                "preserved_state_sha256": preserved,
                "funding_after": funding_after,
                "source_ledger_revision": state["revision"],
            }
            event_digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
            state["events"][event_id] = {"digest": event_digest, "payload": payload}
        book._write(state)
        return {"status": "pair_cancelled_unused", "event_ids": event_ids,
                "revision": state["revision"], "idempotent_replay": False,
                "funding_restored_by_bucket": {
                    bucket: str(amount) for bucket, amount in preview.reusable_by_bucket_usd.items()}}
    finally:
        release_lock(fd)


def _sha256_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()
