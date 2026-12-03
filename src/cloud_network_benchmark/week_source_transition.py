"""Reviewed same-case WEEK source transitions that preserve settled history.

This module is deliberately file-only. It never writes a ledger, makes provider
calls, or authorizes a financial reservation. The coordinator must supply a
reviewed transition document and immutable source references.
"""
from __future__ import annotations

import copy
import hashlib
import json
import tempfile
from pathlib import Path
from typing import Any, Mapping

from .financial_controls import Source, _SOURCE_VALIDATION_CACHE


SCHEMA = "week-source-transition-plan-v1"
_TRANSITION_PLAN_CACHE_MAX = 4
_IMPLEMENTATION_SOURCE_CACHE_MAX = 2


def _canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
        ensure_ascii=False, allow_nan=False).encode("utf-8")


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _file(ref: Mapping[str, Any], label: str) -> tuple[Path, bytes]:
    if not isinstance(ref, Mapping) or set(ref) != {"path", "sha256"}:
        raise ValueError(f"{label} must contain exactly path and sha256")
    path = Path(str(ref["path"]))
    if (not path.is_absolute() or path.is_symlink() or not path.is_file()
            or any(parent.is_symlink() for parent in path.parents)):
        raise ValueError(f"{label} must be an absolute regular file")
    cache = _SOURCE_VALIDATION_CACHE.get()
    if cache is not None:
        data = Source.model_validate(ref).read()
    else:
        data = path.read_bytes()
        if _sha(data) != ref["sha256"]:
            raise ValueError(f"{label} bytes changed")
    return path, data


def _read_json(ref: Mapping[str, Any], label: str) -> tuple[Path, dict[str, Any], bytes]:
    path, raw = _file(ref, label)
    if _SOURCE_VALIDATION_CACHE.get() is not None:
        value = Source.model_validate(ref)._json_for_validation()
    else:
        try:
            value = json.loads(raw)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"{label} is not valid JSON") from exc
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be a JSON object")
    return path, value, raw


def current_implementation_source_sha256_for_operation(repository_root: Path) -> str:
    """Compute the code fingerprint once inside one exclusive ledger operation."""
    from .week_plan_authority import current_implementation_source_sha256

    root = Path(repository_root).absolute()
    cache = _SOURCE_VALIDATION_CACHE.get()
    key = str(root)
    fingerprints = cache.setdefault("implementation_source_sha256", {}) if cache is not None else {}
    if key in fingerprints:
        return fingerprints[key]
    value = current_implementation_source_sha256(root)
    if cache is not None and len(fingerprints) < _IMPLEMENTATION_SOURCE_CACHE_MAX:
        fingerprints[key] = value
    return value



def _card_cost_payload_sha256(card: Mapping[str, Any]) -> Any:
    """Return the cost payload digest using the production card price source."""
    price = card.get("price")
    if isinstance(price, Mapping):
        return price.get("sha256")
    return card.get("cost_payload_sha256")

def _entry_identity(stage: Mapping[str, Any]) -> list[dict[str, Any]]:
    entries = stage.get("entries")
    if not isinstance(entries, list) or len(entries) != 56:
        raise ValueError("transition requires exactly the original 56 WEEK entries")
    fields = ("entry_id", "row_id", "scenario", "priority", "launch_at", "scheduled_start",
        "run_ids", "config_sha256", "runtime_config_sha256", "schedule_sha256",
        "cost_inputs_sha256", "workflow_lifetime_cap_seconds")
    projected = []
    ids: set[str] = set()
    for row in entries:
        if not isinstance(row, dict) or not isinstance(row.get("entry_id"), str):
            raise ValueError("WEEK entry identity is malformed")
        if row["entry_id"] in ids:
            raise ValueError("WEEK entry identity contains duplicates")
        ids.add(row["entry_id"])
        projected.append({key: row.get(key) for key in fields})
    return projected


def _last_report(path: Path) -> dict[str, Any]:
    """Read the final JSON lifecycle report emitted into the campaign log."""
    raw = path.read_bytes()[-1024 * 1024:].decode("utf-8", errors="replace")
    decoder = json.JSONDecoder()
    matches = []
    for index, char in enumerate(raw):
        if char != "{":
            continue
        try:
            value, _ = decoder.raw_decode(raw[index:])
        except json.JSONDecodeError:
            continue
        if (isinstance(value, dict) and "reservation_id" in value and "campaign_id" in value
                and "status" in value and "run_ids" in value):
            matches.append(value)
    if not matches:
        raise ValueError("settled entry log has no source-bound lifecycle report")
    return matches[-1]


def _export_tree_digest(path: Path) -> str:
    if path.is_symlink() or not path.is_dir() or any(item.is_symlink() for item in path.rglob("*")):
        raise ValueError("settled local export is missing or unsafe")
    rows = []
    for item in sorted(path.rglob("*")):
        if item.is_file():
            rows.append({"path": item.relative_to(path).as_posix(), "size": item.stat().st_size,
                "sha256": _sha(item.read_bytes())})
    return _sha(_canonical(rows))


def _terminal_rows(journal: Mapping[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    entries = journal.get("entries")
    if not isinstance(entries, dict):
        raise ValueError("original WEEK journal has no entry map")
    terminal = []
    for entry_id, row in entries.items():
        if not isinstance(row, dict):
            raise ValueError("original WEEK journal entry is malformed")
        if row.get("state") in {"complete", "failed", "missed", "archive_pending_validation"}:
            if row.get("state") == "archive_pending_validation":
                raise ValueError("WEEK source transition blocked by pending archive validation")
            result = row.get("result")
            terminal.append((entry_id, row))
        elif row.get("state") not in {"scheduled"}:
            raise ValueError("WEEK source transition found an active or unknown journal state")
    if not terminal:
        raise ValueError("WEEK source transition requires settled original rows")
    return terminal


def build_transition_plan(*, original_stage_ref: Mapping[str, Any],
        original_journal_ref: Mapping[str, Any], replacement_stage_ref: Mapping[str, Any],
        original_authority_ref: Mapping[str, Any], original_card_ref: Mapping[str, Any],
        replacement_authority_ref: Mapping[str, Any], replacement_card_ref: Mapping[str, Any],
        approval_ref: Mapping[str, Any], ledger_evidence_ref: Mapping[str, Any],
        settled_history_ref: Mapping[str, Any],
        current_source_sha256: str, future_source_sha256: str,
        current_source_commit: str, future_source_commit: str, output_path: Path) -> dict[str, Any]:
    """Build a reviewable plan; all refs are exact byte/hash pairs."""
    opath, old, old_raw = _read_json(original_stage_ref, "original stage")
    jpath, journal, journal_raw = _read_json(original_journal_ref, "original journal")
    npath, new, new_raw = _read_json(replacement_stage_ref, "replacement stage")
    oapath, _original_authority, _ = _read_json(original_authority_ref, "original authority")
    ocpath, original_card, _ = _read_json(original_card_ref, "original financial card")
    apath, _authority, _ = _read_json(replacement_authority_ref, "replacement authority")
    cpath, new_card, _ = _read_json(replacement_card_ref, "replacement financial card")
    approval_path, approval, _ = _read_json(approval_ref, "same-case transition approval")
    ledger_path, ledger, _ = _read_json(ledger_evidence_ref, "read-only ledger evidence")
    history_path, history, _ = _read_json(settled_history_ref, "closed settled-history summary")
    if old.get("stage") != "week" or new.get("stage") != "week":
        raise ValueError("source transition is limited to WEEK")
    if old.get("stage_id") != new.get("stage_id") or old.get("scope_id") != new.get("scope_id"):
        raise ValueError("replacement stage changes original WEEK identity")
    old_root, new_root = old.get("repository_root"), new.get("repository_root")
    if (not isinstance(old_root, str) or not Path(old_root).is_absolute()
            or old_root != new_root or not Path(old_root).is_dir()
            or any(parent.is_symlink() for parent in (Path(old_root), *Path(old_root).parents))):
        raise ValueError("replacement WEEK stage must retain the exact original repository root")
    old_identity, new_identity = _entry_identity(old), _entry_identity(new)
    if old_identity != new_identity:
        raise ValueError("replacement stage changes original WEEK entry/config/schedule/cost/cap scope")
    if old.get("implementation_source_sha256") != current_source_sha256:
        raise ValueError("original stage source fingerprint differs from the stated transition source")
    if new.get("implementation_source_sha256") != future_source_sha256:
        raise ValueError("replacement stage is not bound to the exact future execution source")
    if (not isinstance(current_source_commit, str) or len(current_source_commit) not in {40, 64}
            or not isinstance(future_source_commit, str) or len(future_source_commit) not in {40, 64}):
        raise ValueError("old or future source commit identity is malformed")
    if approval.get("decision") != "approved" or approval.get("scope_id") != old.get("scope_id"):
        raise ValueError("transition approval does not approve this exact WEEK case")
    if approval.get("current_source_sha256") != current_source_sha256 or approval.get("future_source_sha256") != future_source_sha256:
        raise ValueError("transition approval does not bind both source fingerprints")
    if (not isinstance(original_card.get("entries"), list)
            or original_card.get("entries") != approval.get("original_financial_entries")
            or new_card.get("entries") != original_card.get("entries")):
        raise ValueError("replacement financial card does not preserve the exact approved financial entries")
    if (original_card.get("caps") != approval.get("original_caps")
            or new_card.get("caps") != original_card.get("caps")
            or _card_cost_payload_sha256(original_card) != approval.get("cost_payload_sha256")
            or _card_cost_payload_sha256(new_card) != _card_cost_payload_sha256(original_card)):
        raise ValueError("replacement financial card changes approved caps or cost payload")
    if (approval.get("original_authority_sha256") != original_authority_ref.get("sha256")
            or approval.get("original_card_sha256") != original_card_ref.get("sha256")
            or approval.get("replacement_authority_sha256") != replacement_authority_ref.get("sha256")
            or approval.get("replacement_card_sha256") != replacement_card_ref.get("sha256")):
        raise ValueError("transition approval does not bind old and replacement authority/card bytes")
    terminal = _terminal_rows(journal)
    prior_transition = old.get("week_source_transition_plan_ref")
    initialized_commit = current_source_commit
    prior_transition_context = None
    if prior_transition is not None:
        if not isinstance(prior_transition, Mapping):
            raise ValueError("original WEEK transition lineage reference is malformed")
        prior_path = Path(str(prior_transition.get("path", "")))
        prior_plan = validate_transition_plan(prior_path,
            executing_source_sha256=current_source_sha256,
            expected_plan_sha256=prior_transition.get("sha256"))
        if prior_plan["replacement"].get("implementation_commit") != current_source_commit:
            raise ValueError("original WEEK execution commit differs from its prior transition")
        initialized_commit = prior_plan["original"].get("initialized_commit",
            prior_plan["original"].get("implementation_commit"))
        _, prior_replacement_stage, _ = _read_json(prior_plan["replacement"]["stage"],
            "prior replacement WEEK stage")
        prior_transition_context = {"repository_root": old_root,
            "transition_ref": dict(prior_transition), "plan": prior_plan,
            "replacement_stage": prior_replacement_stage}
    records = ledger.get("reservations")
    if not isinstance(records, dict):
        raise ValueError("read-only ledger evidence has no reservation map")
    history_rows = history.get("rows")
    if not isinstance(history_rows, list) or len(history_rows) != len(terminal):
        raise ValueError("settled-history summary must contain every paid terminal row")
    terminal_map = dict(terminal)
    settled = []
    approved_financial = { _sha(_canonical(value)): value
        for value in original_card.get("entries", []) if isinstance(value, dict)}
    for history_row in history_rows:
        required_history_fields = {
                "entry_id", "journal_row_sha256", "result_sha256", "financial_binding_sha256",
                "lifecycle_report_ref", "cleanup_report_ref", "recovery_ref"}
        if (not isinstance(history_row, dict)
                or frozenset(history_row) not in {frozenset(required_history_fields),
                    frozenset(required_history_fields | {"approved_financial_binding_sha256"})}):
            raise ValueError("settled-history row fields are incomplete or unexpected")
        entry_id = history_row.get("entry_id")
        row = terminal_map.get(entry_id)
        if (row is None or history_row.get("journal_row_sha256") != _sha(_canonical(row))
                or history_row.get("result_sha256") != _sha(_canonical(row.get("result")))):
            raise ValueError("settled-history summary does not match exact terminal journal bytes")
        entry = next(item for item in old["entries"] if item["entry_id"] == entry_id)
        if (row.get("state") not in {"complete", "failed"}
                or row.get("result", {}).get("cleanup_open") is not False
                or row.get("export_status") != "verified"
                or row.get("backup_status") != "verified"):
            raise ValueError(f"settled row {entry_id} is not cleanup-closed with verified local export and backup")
        cleanup_path, cleanup, _ = _read_json(history_row["cleanup_report_ref"], f"{entry_id} cleanup report")
        recovery_path, recovery_doc, _ = _read_json(history_row["recovery_ref"], f"{entry_id} recovery record")
        from .orchestration import SavedLifecycleRecovery
        recovery = SavedLifecycleRecovery.validate_unique(recovery_doc).model_dump(mode="json")
        report_path, report_raw = _file(history_row["lifecycle_report_ref"],
            f"{entry_id} lifecycle report source")
        if str(report_path) != str(row.get("result", {}).get("log", "")):
            raise ValueError(f"settled row {entry_id} lifecycle report source differs from its journal log path")
        cli_report = _last_report(report_path)
        providers = cleanup.get("providers")
        if (not isinstance(providers, dict) or set(providers) != set(entry.get("run_ids", {}))
                or cleanup.get("attempt_id") != recovery.get("attempt_id")
                or cleanup.get("attempt_id") != cli_report.get("campaign_id")
                or cleanup.get("original_session_id") != old.get("controller_session_id")
                or recovery.get("reservation_id") != cli_report.get("reservation_id")
                or recovery.get("controller_session_id") != old.get("controller_session_id")
                or {item.get("provider") for item in recovery.get("providers", []) if isinstance(item, dict)}
                    != set(entry.get("run_ids", {}))
                or any(item.get("cleanup_open") is not False or item.get("absence_proved") is not True
                    or item.get("billable_resources_present") is not False or item.get("reconciled") is not True
                    for item in providers.values() if isinstance(item, dict))
                or any(item.get("cleanup_open") is not False for item in recovery.get("providers", [])
                    if isinstance(item, dict))):
            raise ValueError(f"settled row {entry_id} cleanup report and recovery do not prove physical closure")
        export_root = Path(old["results_root"]) / "closed" / entry_id / "export"
        backup_root = Path(old["backup_destination"]) / old["stage_id"] / "closed" / entry_id / "export"
        from .campaign_export import verify_export
        if (not verify_export(export_root) or not verify_export(backup_root)
                or _export_tree_digest(export_root) != _export_tree_digest(backup_root)):
            raise ValueError(f"settled row {entry_id} local export or backup bytes do not verify")
        provenance = json.loads((export_root / "export-provenance.json").read_text(encoding="utf-8"))
        if (provenance.get("evidence_status") != "not_validated"
                or provenance.get("transport_status") != "integrity_only"):
            raise ValueError(f"settled row {entry_id} export must remain accurately classified as integrity-only")
        reservation_ids = [cli_report.get("reservation_id")]
        source_records = [records.get(rid) for rid in reservation_ids]
        if (len(reservation_ids) != 1 or not isinstance(source_records[0], dict)
                or not isinstance(source_records[0].get("financial", {}).get("binding"), dict)):
            raise ValueError(f"settled row {entry_id} does not match an existing current ledger hold with a unique binding")
        actual_binding = source_records[0]["financial"]["binding"]
        actual_binding_sha256 = _sha(_canonical(actual_binding))
        if actual_binding_sha256 != history_row["financial_binding_sha256"]:
            raise ValueError(f"settled row {entry_id} financial binding differs from its closed-history evidence")
        approved_binding = approved_financial.get(actual_binding_sha256)
        if approved_binding is None and prior_transition_context is not None:
            from .week_source_transition import transition_history_binding_matches
            matched = [candidate for candidate in original_card["entries"]
                if transition_history_binding_matches(actual_binding, [candidate],
                    context=prior_transition_context)]
            if len(matched) == 1:
                approved_binding = matched[0]
        if approved_binding is None:
            raise ValueError(f"settled terminal financial binding is outside the authenticated original 56-entry scope")
        approved_binding_sha256 = _sha(_canonical(approved_binding))
        declared_approved_sha256 = history_row.get("approved_financial_binding_sha256")
        if (declared_approved_sha256 is not None and declared_approved_sha256 != approved_binding_sha256):
            raise ValueError(f"settled row {entry_id} approved financial source alias changed")
        if (cli_report.get("campaign_id") != approved_binding.get("campaign_id")
                or cli_report.get("config_id") != approved_binding.get("config_id")
                or cli_report.get("run_ids") != approved_binding.get("run_ids")):
            raise ValueError(f"settled row {entry_id} lifecycle report differs from its original approved entry")
        holds = []
        for rid in reservation_ids:
            ledger_record = records.get(rid)
            if not isinstance(ledger_record, dict) or ledger_record.get("cleanup_open") is not False:
                raise ValueError(f"settled row {entry_id} does not match an existing current ledger hold")
            record_sha = _sha(_canonical(ledger_record))
            financial = ledger_record.get("financial", {})
            binding = financial.get("binding") if isinstance(financial, dict) else None
            request = ledger_record.get("request", {})
            if (not isinstance(binding, dict) or _sha(_canonical(binding)) != history_row["financial_binding_sha256"]
                    or binding != actual_binding or not isinstance(request, dict)
                    or request.get("campaign_id") != approved_binding.get("campaign_id")
                    or request.get("config_id") != approved_binding.get("config_id")
                    or ledger_record.get("child_identities") != approved_binding.get("run_ids")
                    or rid not in reservation_ids):
                raise ValueError(f"settled row {entry_id} ledger record differs from the original financial binding")
            if (ledger_record.get("lifecycle_terminal") is not True
                    or ledger_record.get("provider_cleanup") != {p: True for p in entry.get("run_ids", {})}):
                raise ValueError(f"settled row {entry_id} current ledger does not confirm terminal provider cleanup")
            holds.append({"reservation_id": rid, "record_sha256": record_sha,
                "reserved_cost_usd": ledger_record.get("reserved_cost_usd"),
                "financial_binding_sha256": history_row["financial_binding_sha256"]})
        settled.append({"entry_id": entry_id, "journal_row_sha256": history_row["journal_row_sha256"],
            "result_sha256": history_row["result_sha256"],
            "financial_binding_sha256": history_row["financial_binding_sha256"],
            **({"approved_financial_binding_sha256": approved_binding_sha256}
                if approved_binding_sha256 != actual_binding_sha256 else {}),
            "lifecycle_report": dict(history_row["lifecycle_report_ref"]),
            "reservation_holds": holds,
            "cleanup_report": dict(history_row["cleanup_report_ref"]),
            "recovery": dict(history_row["recovery_ref"]),
            "export_tree_sha256": _export_tree_digest(export_root),
            "export_evidence_status": "not_validated"})
    if ({item["entry_id"] for item in settled} != set(terminal_map)
            or len({item["entry_id"] for item in settled}) != len(terminal)):
        raise ValueError("settled history is not uniquely bound")
    future_ids = [item["entry_id"] for item in new_identity if item["entry_id"] not in {r[0] for r in terminal}]
    if len(future_ids) + len(settled) != 56:
        raise ValueError("source transition must partition the original 56 WEEK entries")
    original_payload = {"stage": dict(original_stage_ref), "journal": dict(original_journal_ref),
        "stage_sha256": _sha(old_raw), "journal_sha256": _sha(journal_raw),
        "implementation_source_sha256": current_source_sha256,
        "implementation_commit": current_source_commit}
    if prior_transition is not None:
        original_payload.update(initialized_commit=initialized_commit,
            prior_transition=dict(prior_transition))
    payload = {"schema": SCHEMA, "transition_id": approval.get("transition_id"),
        "original": original_payload,
        "replacement": {"stage": dict(replacement_stage_ref), "authority": dict(replacement_authority_ref),
            "financial_card": dict(replacement_card_ref), "stage_sha256": _sha(new_raw),
            "implementation_source_sha256": future_source_sha256,
            "implementation_commit": future_source_commit},
        "original_authority": dict(original_authority_ref), "original_financial_card": dict(original_card_ref),
        "approval": dict(approval_ref), "ledger_evidence": dict(ledger_evidence_ref),
        "settled_history_source": dict(settled_history_ref),
        "case_identity_sha256": _sha(_canonical(old_identity)),
        "caps_sha256": _sha(_canonical(approval.get("original_caps"))),
        "cost_payload_sha256": approval.get("cost_payload_sha256"),
        "settled_history": settled, "future_entry_ids": future_ids,
        "preserved_bytes": {"stage": dict(original_stage_ref), "journal": dict(original_journal_ref)},
        "accounting": {"settled_count": len(settled), "future_count": len(future_ids),
            "settled_holds_counted_once": True, "ledger_writes": 0, "new_reservations": 0}}
    plan = {**payload, "plan_sha256": _sha(_canonical(payload))}
    output_path = Path(output_path).absolute()
    output_path.parent.mkdir(parents=True, exist_ok=True)
    if output_path.exists() or output_path.is_symlink():
        raise ValueError("transition plan output already exists")
    output_path.write_bytes(_canonical(plan) + b"\n")
    output_path.chmod(0o600)
    return plan


def validate_transition_plan(path: Path, *, executing_source_sha256: str,
        expected_original_source_sha256: str | None = None,
        expected_plan_sha256: str | None = None) -> dict[str, Any]:
    """Re-read every bound input and ensure the plan authorizes only future source."""
    path = Path(path).absolute()
    if path.is_symlink() or not path.is_file() or any(parent.is_symlink() for parent in path.parents):
        raise ValueError("transition plan must be a regular non-symlink file")
    cache = _SOURCE_VALIDATION_CACHE.get()
    if expected_plan_sha256 is not None:
        plan_ref = {"path": str(path), "sha256": expected_plan_sha256}
        raw = Source.model_validate(plan_ref).read() if cache is not None else path.read_bytes()
        if _sha(raw) != expected_plan_sha256:
            raise ValueError("transition plan bytes changed")
    else:
        raw = path.read_bytes()
        plan_ref = {"path": str(path), "sha256": _sha(raw)}
    cache_key = (str(path), plan_ref["sha256"], executing_source_sha256,
        expected_original_source_sha256)
    plans = cache.setdefault("transition_plans", {}) if cache is not None else {}
    if cache is not None and cache_key in plans:
        return copy.deepcopy(plans[cache_key])
    _, plan, _raw = _read_json(plan_ref, "transition plan")
    if plan.get("schema") != SCHEMA:
        raise ValueError("unsupported WEEK source transition plan schema")
    core = {key: value for key, value in plan.items() if key != "plan_sha256"}
    if plan.get("plan_sha256") != _sha(_canonical(core)):
        raise ValueError("WEEK source transition plan digest is invalid")
    original = plan.get("original", {})
    replacement = plan.get("replacement", {})
    if (expected_original_source_sha256 is not None
            and original.get("implementation_source_sha256") != expected_original_source_sha256):
        raise ValueError("WEEK transition original source identity changed")
    if replacement.get("implementation_source_sha256") != executing_source_sha256:
        raise ValueError("WEEK transition future source identity differs from executing source")
    for label, ref in (("original stage", original.get("stage")),
            ("original journal", original.get("journal")),
            ("original authority", plan.get("original_authority")),
            ("original financial card", plan.get("original_financial_card")),
            ("replacement stage", replacement.get("stage")),
            ("replacement authority", replacement.get("authority")),
            ("replacement financial card", replacement.get("financial_card")),
            ("approval", plan.get("approval")), ("ledger evidence", plan.get("ledger_evidence"))):
        _file(ref, label)
    _, original_stage, _ = _read_json(original["stage"], "original stage")
    _, replacement_stage, _ = _read_json(replacement["stage"], "replacement stage")
    _, original_authority, _ = _read_json(plan["original_authority"], "original authority")
    _, original_card, _ = _read_json(plan["original_financial_card"], "original financial card")
    _, replacement_authority, _ = _read_json(replacement["authority"], "replacement authority")
    _, replacement_card, _ = _read_json(replacement["financial_card"], "replacement financial card")
    _, approval, _ = _read_json(plan["approval"], "transition approval")
    prior_transition = original.get("prior_transition")
    initialized_commit = original.get("initialized_commit", original.get("implementation_commit"))
    if prior_transition is not None:
        if not isinstance(prior_transition, Mapping):
            raise ValueError("WEEK transition prior source alias is malformed")
        prior_path = Path(str(prior_transition.get("path", "")))
        prior = validate_transition_plan(prior_path,
            executing_source_sha256=original.get("implementation_source_sha256"),
            expected_plan_sha256=prior_transition.get("sha256"))
        expected_initialized = prior["original"].get("initialized_commit",
            prior["original"].get("implementation_commit"))
        if (prior["replacement"].get("implementation_commit") != original.get("implementation_commit")
                or initialized_commit != expected_initialized):
            raise ValueError("WEEK transition source alias chain does not preserve initialization identity")
    elif initialized_commit != original.get("implementation_commit"):
        raise ValueError("initial WEEK transition changes its initialization commit")
    if (original_stage.get("scope_id") != replacement_stage.get("scope_id")
            or original_stage.get("stage_id") != replacement_stage.get("stage_id")
            or _entry_identity(original_stage) != _entry_identity(replacement_stage)
            or original_card.get("entries") != replacement_card.get("entries")
            or original_card.get("caps") != replacement_card.get("caps")
            or approval.get("decision") != "approved"
            or approval.get("scope_id") != original_stage.get("scope_id")
            or approval.get("current_source_sha256") != original.get("implementation_source_sha256")
            or approval.get("future_source_sha256") != replacement.get("implementation_source_sha256")
            or approval.get("original_authority_sha256") != plan["original_authority"].get("sha256")
            or approval.get("original_card_sha256") != plan["original_financial_card"].get("sha256")
            or approval.get("replacement_authority_sha256") != replacement["authority"].get("sha256")
            or approval.get("replacement_card_sha256") != replacement["financial_card"].get("sha256")
            or approval.get("original_financial_entries") != original_card.get("entries")
            or approval.get("original_caps") != original_card.get("caps")
            or approval.get("cost_payload_sha256") != _card_cost_payload_sha256(original_card)) :
        raise ValueError("WEEK transition approval, authority/card, or original identities changed")
    counts = plan.get("accounting", {})
    settled_count, future_count = len(plan.get("settled_history", [])), len(plan.get("future_entry_ids", []))
    if (counts != {"settled_count": settled_count, "future_count": future_count,
            "settled_holds_counted_once": True, "ledger_writes": 0, "new_reservations": 0}
            or settled_count + future_count != 56):
        raise ValueError("WEEK transition row partition changed")
    # Do not trust a self-consistent plan_sha256 as the approval. Rebuild the
    # complete semantic plan from its source-bound stage, journal, card,
    # authority, approval, ledger readback and settled-history files.
    with tempfile.TemporaryDirectory(prefix="cnb-week-transition-check-") as temp_dir:
        rebuilt = build_transition_plan(
            original_stage_ref=original["stage"], original_journal_ref=original["journal"],
            original_authority_ref=plan["original_authority"],
            original_card_ref=plan["original_financial_card"],
            replacement_stage_ref=replacement["stage"],
            replacement_authority_ref=replacement["authority"],
            replacement_card_ref=replacement["financial_card"],
            approval_ref=plan["approval"], ledger_evidence_ref=plan["ledger_evidence"],
            settled_history_ref=plan["settled_history_source"],
            current_source_sha256=original["implementation_source_sha256"],
            future_source_sha256=replacement["implementation_source_sha256"],
            current_source_commit=original["implementation_commit"],
            future_source_commit=replacement["implementation_commit"],
            output_path=Path(temp_dir) / "rebuilt-plan.json")
    if rebuilt != plan:
        # d223004 briefly emitted two redundant first-transition lineage fields.
        # Accept that exact historical representation by rebuilding it from the
        # same immutable sources; current first-transition output retains the
        # older pinned payload shape.
        if (original.get("prior_transition") is None
                and original.get("initialized_commit") == original.get("implementation_commit")
                and plan.get("original", {}).get("prior_transition") is None):
            compatibility_plan = copy.deepcopy(rebuilt)
            compatibility_plan["original"]["initialized_commit"] = compatibility_plan["original"]["implementation_commit"]
            compatibility_plan["original"]["prior_transition"] = None
            compatibility_payload = {key: value for key, value in compatibility_plan.items()
                if key != "plan_sha256"}
            compatibility_plan["plan_sha256"] = _sha(_canonical(compatibility_payload))
            if compatibility_plan != plan:
                raise ValueError("WEEK transition plan differs from its source-replayed semantic contents")
        else:
            raise ValueError("WEEK transition plan differs from its source-replayed semantic contents")
    if cache is not None and len(plans) < _TRANSITION_PLAN_CACHE_MAX:
        plans[cache_key] = copy.deepcopy(plan)
    return plan


def execution_source_binding(runtime: Mapping[str, Any], *, transition_plan: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Keep initialization provenance distinct from a reviewed future execution source."""
    initialized = runtime.get("initialized_revisions")
    implementation = runtime.get("implementation_revision")
    if not isinstance(initialized, list) or len(initialized) != 1:
        raise ValueError("initialized campaign provenance is incomplete")
    if transition_plan is None:
        if initialized != [implementation]:
            raise ValueError("initialized campaign provenance differs from current implementation")
        return {"initialized_revisions": list(initialized), "execution_revision": implementation,
            "transition_plan_sha256": None}
    replacement = transition_plan.get("replacement", {})
    original = transition_plan.get("original", {})
    commit = replacement.get("implementation_commit")
    if (not isinstance(commit, str) or len(commit) not in {40, 64}
            or replacement.get("implementation_source_sha256") is None
            or initialized != [original.get("initialized_commit",
                original.get("implementation_commit"))]
            or implementation != commit):
        raise ValueError("future execution source commit is invalid")
    return {"initialized_revisions": list(initialized), "execution_revision": commit,
        "transition_plan_sha256": transition_plan.get("plan_sha256"),
        "initialized_implementation_revision": initialized[0],
        "future_execution_source_sha256": replacement.get("implementation_source_sha256")}


def same_financial_scope_except_execution_source(current: Mapping[str, Any],
        approved: Mapping[str, Any], *, repository_root: Path) -> bool:
    """Compare all financial fields while permitting only implementation code source deltas.

    Runtime/config/bootstrap/Terraform and every non-code source remain exact. The full
    current implementation fingerprint is independently checked by transition-plan
    validation before this comparison is used.
    """
    root = Path(repository_root).absolute()
    if (root.is_symlink() or not root.is_dir()
            or any(parent.is_symlink() for parent in (root, *root.parents))):
        return False
    source_root = root / "src" / "cloud_network_benchmark"

    def implementation_source(path: Any) -> bool:
        if not isinstance(path, str) or not Path(path).is_absolute():
            return False
        try:
            Path(path).relative_to(source_root)
        except ValueError:
            return False
        return Path(path).suffix == ".py"

    def normalized(value: Mapping[str, Any]) -> dict[str, Any]:
        result = copy.deepcopy(dict(value))
        runtime = result.get("runtime")
        if not isinstance(runtime, dict):
            return result
        for key in ("implementation_revision", "execution_source_transition"):
            runtime.pop(key, None)
        sources = runtime.get("sources")
        if isinstance(sources, list):
            runtime["sources"] = [row for row in sources
                if not isinstance(row, dict) or not implementation_source(row.get("path"))]
        return result
    return normalized(current) == normalized(approved)


def matching_transition_authority_entries(current: Mapping[str, Any],
        approved_entries: list[Any], *, repository_root: Path) -> list[Mapping[str, Any]]:
    """Use immutable row identity to narrow source-alias validation to one card row.

    WEEK card rows have unique provider run IDs. Campaign and config IDs are checked
    alongside them before running the more expensive full financial-scope comparison.
    The full comparison remains the authorization check for the sole candidate.
    """
    if not isinstance(current, Mapping):
        return []
    run_ids = current.get("run_ids")
    campaign_id, config_id = current.get("campaign_id"), current.get("config_id")
    if not isinstance(run_ids, Mapping) or not isinstance(campaign_id, str) or not isinstance(config_id, str):
        return []
    candidates = [entry for entry in approved_entries if isinstance(entry, Mapping)
        and entry.get("run_ids") == run_ids
        and entry.get("campaign_id") == campaign_id
        and entry.get("config_id") == config_id]
    if len(candidates) != 1:
        return []
    candidate = candidates[0]
    return [candidate] if same_financial_scope_except_execution_source(current, candidate,
        repository_root=repository_root) else []


def week_scope_entry_binding_sha256(current: Mapping[str, Any], approved: Mapping[str, Any], *,
        source_transition_validated: bool) -> str:
    """Use the frozen binding hash for scope replay only after exact source alias validation."""
    from .financial_controls import digest
    if source_transition_validated:
        return digest(approved)
    return digest(current)


def load_transition_history_context(*, transition_ref: Mapping[str, Any],
        financial_card_ref: Mapping[str, Any], authority_ref: Mapping[str, Any],
        expected_scope_id: str, expected_stage_id: str, expected_batch_id: str,
        repository_root: Path) -> dict[str, Any] | None:
    """Validate the immutable transition once for one history-check operation."""
    try:
        root = Path(repository_root).absolute()
        plan_path = Path(str(transition_ref.get("path", "")))
        if _SOURCE_VALIDATION_CACHE.get() is not None:
            raw = Source(path=str(plan_path), sha256=transition_ref.get("sha256")).read()
        else:
            raw = plan_path.read_bytes()
        if (not plan_path.is_absolute() or plan_path.is_symlink()
                or _sha(raw) != transition_ref.get("sha256")):
            return None
        source_sha = current_implementation_source_sha256_for_operation(root)
        plan = validate_transition_plan(plan_path, executing_source_sha256=source_sha,
            expected_plan_sha256=transition_ref.get("sha256"))
        replacement = plan["replacement"]
        if (replacement.get("financial_card") != dict(financial_card_ref)
                or replacement.get("authority") != dict(authority_ref)):
            return None
        _, replacement_stage, _ = _read_json(replacement["stage"], "replacement WEEK stage")
        _, replacement_card, _ = _read_json(replacement["financial_card"], "replacement WEEK financial card")
        if (replacement_stage.get("repository_root") != str(root)
                or replacement_stage.get("scope_id") != expected_scope_id
                or replacement_stage.get("stage_id") != expected_stage_id
                or replacement_card.get("ledger_scope_id") != expected_scope_id
                or replacement_card.get("stage_id") != expected_stage_id
                or replacement_card.get("batch_id") != expected_batch_id):
            return None
        return {"plan": plan, "replacement_stage": replacement_stage,
            "transition_ref": dict(transition_ref), "financial_card_ref": dict(financial_card_ref),
            "authority_ref": dict(authority_ref), "repository_root": str(root)}
    except (OSError, KeyError, TypeError, ValueError):
        return None


def transition_history_binding_matches(candidate: Mapping[str, Any], approved_entries: list[Any], *,
        context: Mapping[str, Any]) -> bool:
    """Authorize a new ledger row only as one of this transition's future entries."""
    try:
        root = Path(str(context["repository_root"]))
        current_transition = candidate.get("runtime", {}).get("execution_source_transition")
        transition_ref = context["transition_ref"]
        plan = context["plan"]
        replacement_stage = context["replacement_stage"]
        expected_transition = {"path": transition_ref.get("path"),
            "sha256": transition_ref.get("sha256"), "plan_sha256": plan.get("plan_sha256"),
            "execution_source_sha256": plan["replacement"].get("implementation_source_sha256"),
            "execution_revision": plan["replacement"].get("implementation_commit"),
            "initialized_revision": plan["original"].get("initialized_commit",
                plan["original"].get("implementation_commit"))}
        runtime = candidate.get("runtime", {})
        if (not isinstance(current_transition, Mapping)
                or dict(current_transition) != expected_transition
                or runtime.get("implementation_revision") != plan["replacement"]["implementation_commit"]
                or runtime.get("initialized_revisions") != [plan["original"].get("initialized_commit",
                    plan["original"]["implementation_commit"])]):
            return False
        approved = [entry for entry in approved_entries if isinstance(entry, Mapping)
            and entry.get("run_ids") == candidate.get("run_ids")
            and same_financial_scope_except_execution_source(candidate, entry,
                repository_root=root)]
        if len(approved) != 1:
            return False
        stage_entries = [entry for entry in replacement_stage.get("entries", [])
            if isinstance(entry, Mapping) and entry.get("run_ids") == candidate.get("run_ids")]
        return (len(stage_entries) == 1
            and stage_entries[0].get("entry_id") in plan.get("future_entry_ids", []))
    except (KeyError, TypeError, ValueError):
        return False


def materialize_transition_stage(plan_path: Path, *, output_directory: Path,
        executing_source_sha256: str) -> dict[str, str]:
    """Create a new current stage/journal pair while retaining old bytes intact.

    The copied journal keeps every original entry record byte-equivalent at the
    JSON value level. Only its stage input digests and transition metadata are
    rebound to the new prepared-stage source. The original files are read-only
    inputs and are never modified.
    """
    plan = validate_transition_plan(plan_path, executing_source_sha256=executing_source_sha256)
    _, original_journal, _ = _read_json(plan["original"]["journal"], "original journal")
    _, replacement_stage, _ = _read_json(plan["replacement"]["stage"], "replacement stage")
    stage = copy.deepcopy(replacement_stage)
    records = copy.deepcopy(original_journal.get("entries"))
    if not isinstance(records, dict) or set(records) != {row["entry_id"] for row in stage["entries"]}:
        raise ValueError("original journal identities differ from replacement WEEK stage")
    for row in stage["entries"]:
        if row["entry_id"] not in plan["future_entry_ids"]:
            continue
        record = records[row["entry_id"]]
        if record.get("state") != "scheduled":
            raise ValueError("replacement journal cannot change a future entry state")
    stage["week_source_transition_plan_ref"] = {"path": str(Path(plan_path).absolute()),
        "sha256": _sha(Path(plan_path).read_bytes())}
    stage["week_source_transition_plan_sha256"] = plan["plan_sha256"]
    stage["implementation_source_sha256"] = executing_source_sha256
    from .campaign import _entry_digests, _stage_digest
    journal = copy.deepcopy(original_journal)
    journal["entries"] = records
    journal["source_transition"] = {"plan_sha256": plan["plan_sha256"],
        "original_journal_sha256": plan["original"]["journal_sha256"],
        "original_stage_sha256": plan["original"]["stage_sha256"],
        "original_implementation_source_sha256": plan["original"]["implementation_source_sha256"],
        "future_implementation_source_sha256": executing_source_sha256,
        "future_implementation_commit": plan["replacement"]["implementation_commit"]}
    journal["input_digests"] = {row["entry_id"]: _entry_digests(row) for row in stage["entries"]}
    journal["stage_sha256"] = _stage_digest(stage)
    output_directory = Path(output_directory).absolute()
    if output_directory.exists() or output_directory.is_symlink():
        raise ValueError("transition materialization output directory already exists")
    output_directory.mkdir(parents=True, mode=0o700)
    stage_path, journal_path = output_directory / "prepared-stage.json", output_directory / "campaign-journal.json"
    stage_path.write_bytes(_canonical(stage) + b"\n")
    journal_path.write_bytes(_canonical(journal) + b"\n")
    stage_path.chmod(0o600); journal_path.chmod(0o600)
    return {"prepared_stage_path": str(stage_path), "journal_path": str(journal_path),
        "stage_sha256": _sha(stage_path.read_bytes()), "journal_sha256": _sha(journal_path.read_bytes()),
        "transition_plan_sha256": plan["plan_sha256"]}
