"""Isolated F09 lifecycle command parser and read-only admission preview."""
from __future__ import annotations

import argparse
import json
import hashlib
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Sequence

from .admission import load_cost_inputs
from .config import resolve_campaign
from .scheduling import load_schedule
from .lifecycle_bundle import recommend_calibration_common_n
from .lifecycle_runtime import _constant, _object, load_runtime_config, load_initialized_campaign


def _archive_status_projection(result: Any) -> dict[str, Any]:
    """Keep durable nonsecret archive outcome without request/session data."""
    outcome = result.values.get("retrieve")
    evidence = getattr(outcome, "evidence", None)
    status = getattr(evidence, "archive_status", None)
    if not isinstance(status, dict):
        return {"status": "not_configured", "verified": False}
    keys = {"status", "verified", "bucket", "prefix", "manifest_sha256", "archive_bytes",
        "controller_archive_disk_bytes", "staging_peak_bytes", "staging_filesystem_free_bytes",
        "completion_generation", "reason", "error", "partial_objects"}
    return {key: status[key] for key in sorted(keys & status.keys())}


def _redact_diagnostic(value: Any) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    value = re.sub(r"-----BEGIN [^-]+-----.*?-----END [^-]+-----", "[REDACTED_KEY]", value, flags=re.S)
    value = re.sub(r"-----BEGIN [^-]+-----.*\Z", "[REDACTED_KEY]", value, flags=re.S)
    value = re.sub(r"(?i)\bBearer\s+[^\s,;]+", "Bearer [REDACTED]", value)
    sensitive_env = r"(?:password|token|secret|private[_-]?key|authorization|api[_-]?key|access[_-]?key|client[_-]?secret|sig)"
    def redact_systemd_environment(match: re.Match[str]) -> str:
        line = match.group(0)
        keys = re.findall(r"\b([A-Za-z_][A-Za-z0-9_]*)\s*=", match.group(2))
        if any(re.search(sensitive_env, key, re.I) for key in keys):
            ending = "\n" if line.endswith("\n") else ""
            return match.group(1) + "[REDACTED]" + ending
        return match.group(0)
    value = re.sub(r"(?im)(\bEnvironment\s*=)(.*?)(?=(?:\s+Environment\s*=)|[\r\n]|$)",
                   redact_systemd_environment, value)
    sensitive = r"password|token|secret|private[_ -]?key|authorization|api[_ -]?key|access[_ -]?key|client[_ -]?secret|sig"
    value = re.sub(rf"(?i)([\"']?\b(?:{sensitive})\b[\"']?\s*[:=]\s*)(\"[^\"]*\"|'[^']*'|[^\s,}}]+)",
                   r"\1[REDACTED]", value)
    value = re.sub(rf"(?i)(\b(?:{sensitive})\b\s*:\s*)(?:Bearer\s+)?[^\s,;}}]+",
                   r"\1[REDACTED]", value)
    environment_secret = (r"(?i)(\b[A-Za-z_][A-Za-z0-9_]*(?:password|token|secret|private[_-]?key|"
        r"authorization|api[_-]?key|access[_-]?key|client[_-]?secret|sig)[A-Za-z0-9_]*\s*=\s*)"
        r"(\"[^\"]*\"|'[^']*'|[^\s,;}}]+)")
    value = re.sub(environment_secret, r"\1[REDACTED]", value)
    value = re.sub(r"[\r\n\t]+", " ", value)
    return value


def _bounded_diagnostic(value: Any, limit: int = 240) -> str | None:
    redacted = _redact_diagnostic(value)
    return redacted[:limit] if redacted else None


def _safe_diagnostic_payload(value: Any, *, byte_limit: int = 512) -> dict[str, Any]:
    """Retain a bounded redacted diagnostic with explicit source and retained sizes."""
    source = value if isinstance(value, str) else ""
    source_bytes = len(source.encode("utf-8"))
    source_prefix = source.encode("utf-8")[:4096]
    scan = source_prefix.decode("utf-8", errors="ignore")
    sanitized = _redact_diagnostic(scan) or ""
    sanitized_bytes = sanitized.encode("utf-8")
    retained = sanitized_bytes[:byte_limit].decode("utf-8", errors="ignore")
    retained_bytes = retained.encode("utf-8")
    return {"diagnostic": retained or None,
        "retained_diagnostic_sha256": hashlib.sha256(retained_bytes).hexdigest() if retained else None,
        "source_bytes": source_bytes, "scanned_source_bytes": len(source_prefix),
        "sanitized_bytes": len(sanitized_bytes), "retained_bytes": len(retained_bytes),
        "diagnostic_truncated": len(sanitized_bytes) > byte_limit,
        "source_scan_truncated": len(source_prefix) < source_bytes}


def _bind_week_financial_authorization(runtime: dict[str, Any], *, source_path: Path,
                                      source_sha256: str, evidence_id: str,
                                      authority_ref: dict[str, Any], receipt_ref: dict[str, Any] | None = None) -> None:
    """Bind the frozen WEEK financial card while retaining other gate sources."""
    evidence = runtime.get("approval_evidence", {})
    if not isinstance(evidence, dict):
        raise ValueError("runtime approval evidence must be an object")
    runtime["approval_evidence"] = {**evidence, "paid_authorization": {
        "evidence_id": evidence_id, "source_path": str(source_path), "source_sha256": source_sha256},
        "week_plan_authority": authority_ref,
        **({"week_financial_freshness_receipt": receipt_ref} if receipt_ref is not None else {})}

def _prepare_failure_projection(run_id: str, provider: str, outcome: Any) -> dict[str, Any] | None:
    """Project bounded failed-prepare diagnostics, never raw console/request data."""
    evidence = getattr(outcome, "evidence", None)
    if getattr(outcome, "stage", None) != "prepare" or getattr(outcome, "succeeded", None) is not False:
        return None
    components = evidence if isinstance(evidence, dict) else {}
    command_rows, failures = [], []
    for component_name in ("bootstrap", "readiness"):
        component = components.get(component_name)
        if component is None:
            continue
        failure = getattr(component, "failure", None)
        if failure is not None:
            occurred = getattr(failure, "occurred_at", None)
            details = getattr(failure, "details", {}) or {}
            last = details.get("last_observation")
            raw_diagnostic = next((value for value in (details.get("stderr"), details.get("stdout"))
                if isinstance(value, str) and value), "")
            if not raw_diagnostic and isinstance(last, dict):
                raw_diagnostic = last.get("observation", "")
            diagnostic = _safe_diagnostic_payload(raw_diagnostic)
            failure_row = {"component": component_name,
                "category": _bounded_diagnostic(getattr(failure, "category", None), 80),
                "message": _bounded_diagnostic(getattr(failure, "message", None)),
                "action_id": _bounded_diagnostic(getattr(failure, "action_id", None), 120),
                "occurred_at": occurred.isoformat() if occurred is not None else None,
                **diagnostic}
            listener_identity = details.get("listener_identity")
            if isinstance(listener_identity, dict):
                cat_diagnostic = _safe_diagnostic_payload(listener_identity.get("systemctl_cat_stdout"))
                source_bytes = listener_identity.get("systemctl_cat_source_bytes")
                if type(source_bytes) is int and source_bytes >= 0:
                    cat_diagnostic["source_bytes"] = source_bytes
                failure_row["listener_identity"] = {
                    "first_failed_predicate": _bounded_diagnostic(
                        listener_identity.get("first_failed_predicate"), 120),
                    "systemctl_show_outcome": _bounded_diagnostic(
                        listener_identity.get("systemctl_show_outcome"), 40),
                    "systemctl_show_exit_code": listener_identity.get("systemctl_show_exit_code"),
                    "systemctl_cat_outcome": _bounded_diagnostic(
                        listener_identity.get("systemctl_cat_outcome"), 40),
                    "systemctl_cat_exit_code": listener_identity.get("systemctl_cat_exit_code"),
                    "systemctl_cat": cat_diagnostic,
                }
            if isinstance(last, dict):
                failure_row["last_observation"] = {
                    "predicate": _bounded_diagnostic(last.get("predicate"), 120),
                    "outcome": _bounded_diagnostic(last.get("outcome"), 40),
                    "healthy": last.get("healthy") if type(last.get("healthy")) is bool else None,
                    "remaining_seconds": last.get("remaining_seconds")}
            failures.append(failure_row)
        actions = list(getattr(component, "actions", ()) or ())
        failure_action_id = _bounded_diagnostic(getattr(failure, "action_id", None), 120)
        for index, action in enumerate(actions):
            result = getattr(action, "result", {}) or {}
            if hasattr(result, "model_dump"):
                result = result.model_dump(mode="json")
            if not isinstance(result, dict):
                result = {}
            row = {"action_id": _bounded_diagnostic(getattr(action, "action_id", None), 120),
                "action_type": _bounded_diagnostic(getattr(action, "action_type", None), 40),
                "role": _bounded_diagnostic(getattr(action, "role", None), 40),
                "outcome": _bounded_diagnostic(result.get("outcome"), 40),
                "exit_code": result.get("exit_code"), "started_at": result.get("started_at"),
                "finished_at": result.get("finished_at"), "duration_seconds": result.get("duration_seconds"),
                "diagnostic": _bounded_diagnostic(result.get("diagnostic") or result.get("error"))}
            referenced = failure_action_id is not None and row["action_id"] == failure_action_id
            failed = row["outcome"] not in (None, "succeeded")
            command_rows.append((referenced or failed, component_name == "readiness", index, row))
    command_rows.sort(key=lambda entry: (not entry[0], not entry[1], -entry[2]))
    commands = [entry[3] for entry in command_rows[:32]]
    return {"run_id": run_id, "provider": provider, "stage": "prepare",
        "failure_type": _bounded_diagnostic(components.get("failure_type"), 80),
        "failure_message": _bounded_diagnostic(components.get("failure_message")),
        "failures": failures[:8], "failures_truncated": len(failures) > 8,
        "commands": commands, "commands_truncated": len(command_rows) > 32}


def _measurement_failure_projection(run_id: str, provider: str, outcome: Any) -> dict[str, Any] | None:
    """Project bounded failed-measurement evidence without changing its outcome."""
    if (getattr(outcome, "stage", None) != "measure"
            or getattr(outcome, "succeeded", None) is not False):
        return None
    evidence = getattr(outcome, "evidence", None)
    raw_failure = evidence.get("failure") if isinstance(evidence, dict) else getattr(evidence, "failure", None)
    actions = (evidence.get("actions", ()) if isinstance(evidence, dict)
        else getattr(evidence, "actions", ())) or ()
    raw_outcome = getattr(evidence, "outcome", None)
    source_bytes = getattr(evidence, "outcome_source_bytes", None)
    failure_rows = []
    if raw_outcome is not None:
        rows = getattr(raw_outcome, "failures", ()) or ()
        for row in rows[:8]:
            if hasattr(row, "model_dump"):
                row = row.model_dump(mode="json")
            if isinstance(row, dict):
                failure_rows.append({
                    "category": _bounded_diagnostic(row.get("category"), 80),
                    "message": _bounded_diagnostic(row.get("message"), 240),
                    "action_id": _bounded_diagnostic(row.get("action_id"), 120),
                    "occurred_at": _bounded_diagnostic(row.get("occurred_at"), 48),
                })
    command_rows = []
    for index, action in enumerate(actions):
        result = getattr(action, "result", {}) or {}
        if hasattr(result, "model_dump"):
            result = result.model_dump(mode="json")
        if not isinstance(result, dict):
            result = {}
        diagnostic = result.get("stderr") or result.get("stdout") or result.get("diagnostic") or result.get("error")
        command_rows.append((result.get("outcome") not in (None, "succeeded"), index, {
            "action_id": _bounded_diagnostic(getattr(action, "action_id", None), 120),
            "action_type": _bounded_diagnostic(getattr(action, "action_type", None), 40),
            "role": _bounded_diagnostic(getattr(action, "role", None), 40),
            "outcome": _bounded_diagnostic(result.get("outcome"), 40),
            "exit_code": result.get("exit_code") if type(result.get("exit_code")) is int else None,
            "started_at": _bounded_diagnostic(result.get("started_at"), 48),
            "finished_at": _bounded_diagnostic(result.get("finished_at"), 48),
            "duration_seconds": (result.get("duration_seconds")
                if type(result.get("duration_seconds")) in (int, float) else None),
            **_safe_diagnostic_payload(diagnostic),
        }))
    command_rows.sort(key=lambda row: (not row[0], row[1]))
    projected = {"run_id": run_id, "provider": provider, "stage": "measure",
        "failure": _safe_diagnostic_payload(raw_failure),
        "outcome": _bounded_diagnostic(getattr(raw_outcome, "outcome", None), 40),
        "guest_failures": failure_rows, "guest_failures_truncated": len(
            getattr(raw_outcome, "failures", ()) or ()) > 8,
        "commands": [row[2] for row in command_rows[:32]],
        "commands_truncated": len(command_rows) > 32}
    if isinstance(source_bytes, bytes):
        projected["outcome_source"] = {"source_bytes": len(source_bytes),
            "source_sha256": hashlib.sha256(source_bytes).hexdigest()}
    return projected


def _close_failure_projection(run_id: str, provider: str, outcome: Any) -> dict[str, Any] | None:
    """Project bounded close-stage failure evidence without inventing a cause."""
    if (getattr(outcome, "stage", None) != "close"
            or getattr(outcome, "succeeded", None) is not False):
        return None
    evidence = getattr(outcome, "evidence", None)
    if not isinstance(evidence, dict):
        evidence = {}
    diagnostics = evidence.get("diagnostics", {})
    rows = {}
    if isinstance(diagnostics, dict):
        for role in ("vm_a", "vm_b"):
            value = diagnostics.get(role)
            if value is None:
                continue
            failures = getattr(value, "failures", ()) or ()
            rows[role] = {"state": _bounded_diagnostic(getattr(value, "state", None), 40),
                "closed_at": _bounded_diagnostic(getattr(value, "closed_at", None), 48),
                "failure_count": len(failures),
                "failures": [_bounded_diagnostic(item, 240) for item in failures[:8]]}
    listeners = evidence.get("listeners")
    observations = getattr(listeners, "observations", {}) if listeners is not None else {}
    listener_rows = {}
    if isinstance(observations, dict):
        for name, value in list(observations.items())[:8]:
            if isinstance(value, dict):
                listener_rows[_bounded_diagnostic(name, 40)] = {
                    key: _bounded_diagnostic(value.get(key), 120)
                    for key in ("ActiveState", "LoadState", "MainPID", "closure_timestamp_basis", "closed_at_utc")
                    if value.get(key) is not None}
    return {"run_id": run_id, "provider": provider, "stage": "close",
        "failure": _safe_diagnostic_payload(evidence.get("failure")),
        "diagnostics": rows, "listeners": listener_rows,
        "measurement_ended_at": _bounded_diagnostic(evidence.get("measurement_ended_at"), 48)}


def _retrieve_failure_projection(run_id: str, provider: str, outcome: Any) -> dict[str, Any] | None:
    """Project bounded retrieve-stage failure evidence without request identities."""
    if (getattr(outcome, "stage", None) != "retrieve"
            or getattr(outcome, "succeeded", None) is not False):
        return None
    evidence = getattr(outcome, "evidence", None)
    if isinstance(evidence, dict):
        raw_failure = evidence.get("failure")
        raw_details = evidence.get("details")
        raw_actions = evidence.get("actions", ())
        raw_failures = evidence.get("failures", ())
    else:
        raw_failure = getattr(evidence, "failure", None)
        raw_details = getattr(evidence, "details", None)
        raw_actions = getattr(evidence, "actions", ())
        raw_failures = getattr(evidence, "failures", ())

    def safe_detail(value: Any) -> str | None:
        if isinstance(value, str):
            return value
        if isinstance(value, (list, tuple)):
            messages = []
            for row in value[:8]:
                # Pydantic validation errors are (location, message, ...);
                # locations can contain source values, so retain only message.
                candidate = row.get("msg") if isinstance(row, dict) else (
                    row[1] if isinstance(row, (list, tuple)) and len(row) > 1 else None)
                if isinstance(candidate, str) and candidate:
                    messages.append(candidate)
            return "; ".join(messages) if messages else None
        return None

    failure_text = raw_failure if isinstance(raw_failure, str) else ""
    prefix = failure_text.split(":", 1)[0] if ":" in failure_text else ""
    exception_type = prefix if re.fullmatch(r"[A-Za-z][A-Za-z0-9_.]{0,79}", prefix) else None
    actions = list(raw_actions or ())
    projected_actions = []
    allowed_action_types = {"ssh", "scp", "command", "gcs_stat", "gcs_upload",
        "gcs_download", "gcs_delete"}
    for action in actions[:16]:
        action_type = getattr(action, "action_type", None)
        role = getattr(action, "role", None)
        result = getattr(action, "result", {}) or {}
        if isinstance(action, dict):
            action_type = action.get("action_type")
            role = action.get("role")
            result = action.get("result", {}) or {}
        if hasattr(result, "model_dump"):
            result = result.model_dump(mode="json")
        if not isinstance(result, dict):
            result = {}
        diagnostic = result.get("diagnostic") or result.get("error") or result.get("stderr")
        projected_actions.append({
            "action_type": (action_type if isinstance(action_type, str)
                and action_type in allowed_action_types else "other"),
            "role": role if isinstance(role, str) and role in {"vm_a", "vm_b"} else None,
            "outcome": _bounded_diagnostic(result.get("outcome"), 40),
            "exit_code": result.get("exit_code") if type(result.get("exit_code")) is int else None,
            "diagnostic": _safe_diagnostic_payload(diagnostic),
        })
    failure_rows = list(raw_failures or ())
    failures = []
    for row in failure_rows[:8]:
        if hasattr(row, "model_dump"):
            row = row.model_dump(mode="json")
        if isinstance(row, dict):
            failures.append({
                "category": _bounded_diagnostic(row.get("category"), 80),
                "message": _safe_diagnostic_payload(row.get("message")),
            })
    details_text = safe_detail(raw_details)
    return {
        "run_id": run_id, "provider": provider, "stage": "retrieve",
        "exception_type": exception_type,
        "failure": _safe_diagnostic_payload(failure_text),
        "details": _safe_diagnostic_payload(details_text),
        "failures": failures, "failures_truncated": len(failure_rows) > 8,
        "action_count": len(actions), "actions": projected_actions,
        "actions_truncated": len(actions) > 16,
    }


def _verified_replay_entry(*, capsule_path: Path, capsule_sha256: str,
                           observer: dict[str, Any], repository_root: Path) -> tuple[str, Path]:
    """Bind replay export reuse to this runtime's registered archive-pending entry."""
    capsule_path = Path(capsule_path)
    if capsule_path.is_symlink() or not capsule_path.is_file():
        raise ValueError("replay capsule must be a regular non-symlink file")
    capsule_bytes = capsule_path.read_bytes()
    if hashlib.sha256(capsule_bytes).hexdigest() != capsule_sha256:
        raise ValueError("replay capsule bytes differ from their separately bound digest")
    capsule = json.loads(capsule_bytes)
    if capsule.get("schema_version") != 2 or capsule.get("status") != "archive_pending_replay":
        raise ValueError("replay capsule is not a batch archive-pending capsule")
    stage_path = Path(observer["prepared_stage_path"])
    journal_path = Path(observer["journal_path"])
    if any(path.is_symlink() or not path.is_file() for path in (stage_path, journal_path)):
        raise ValueError("registered prepared stage or campaign journal is unavailable")
    stage = json.loads(stage_path.read_text(encoding="utf-8"))
    journal = json.loads(journal_path.read_text(encoding="utf-8"))
    if (stage.get("stage_id") != observer.get("stage_id")
            or stage.get("stage_id") != journal.get("stage_id")
            or Path(stage.get("repository_root", "")).resolve(strict=True) != repository_root.resolve(strict=True)):
        raise ValueError("registered stage identity or repository root differs from replay runtime")
    results_root = Path(stage.get("results_root", ""))
    if (not results_root.is_absolute() or results_root.is_symlink() or not results_root.is_dir()
            or results_root.resolve(strict=True) != results_root.absolute()):
        raise ValueError("registered stage results root must be an existing real directory")
    results_root = results_root.resolve(strict=True)
    entry_id = observer.get("entry_id")
    entries = [row for row in stage.get("entries", [])
        if isinstance(row, dict) and row.get("entry_id") == entry_id]
    if len(entries) != 1:
        raise ValueError("runtime does not identify exactly one registered campaign entry")
    entry = entries[0]
    capsule_children = capsule.get("child_manifests")
    capsule_provider_results = capsule.get("provider_results")
    capsule_archives = capsule.get("archives")
    if (not isinstance(capsule_children, dict) or not isinstance(capsule_provider_results, dict)
            or not isinstance(capsule_archives, dict) or not capsule_archives):
        raise ValueError("replay capsule provider records are malformed")
    capsule_runs = {provider: str(child.get("run_id"))
        for provider, child in capsule_children.items() if isinstance(child, dict)}
    all_capsule_providers = set(capsule_provider_results)
    registered_runs = entry.get("run_ids")
    partial_week = capsule.get("week_partial") is True
    if (not capsule_runs or not isinstance(registered_runs, dict)
            or set(registered_runs) != all_capsule_providers
            or any(registered_runs.get(provider) != run_id for provider, run_id in capsule_runs.items())
            or not set(capsule_runs) <= all_capsule_providers
            or set(capsule_runs) != set(capsule_archives)
            or (not partial_week and set(capsule_runs) != all_capsule_providers)):
        raise ValueError("registered campaign run ids differ from the replay capsule provider set")
    if partial_week:
        if stage.get("stage") != "week" or capsule.get("comparison_eligibility") not in {
                None, "ineligible_partial_provider_archive"}:
            raise ValueError("partial provider replay is restricted to a WEEK capsule")
    approved_root_text = capsule.get("approved_results_root")
    if partial_week and approved_root_text != str(results_root):
        raise ValueError("partial WEEK replay must bind the prepared stage results root")

    def capsule_source(value: str, label: str) -> Path:
        if not isinstance(value, str) or not value:
            raise ValueError(f"replay capsule {label} path is missing")
        if value.startswith("@approved-results/"):
            if approved_root_text != str(results_root):
                raise ValueError("capsule approved results root differs from the prepared stage")
            relative = Path(value.removeprefix("@approved-results/"))
            if relative.is_absolute() or ".." in relative.parts or not relative.parts:
                raise ValueError(f"replay capsule {label} path is unsafe")
            unresolved = results_root / relative
            if any(parent.is_symlink() for parent in (unresolved, *unresolved.parents)
                    if parent == results_root or results_root in parent.parents):
                raise ValueError(f"replay capsule {label} contains a symlink component")
            target = unresolved.resolve(strict=True)
            if target != results_root and results_root not in target.parents:
                raise ValueError(f"replay capsule {label} escapes the prepared results root")
            return target
        relative = Path(value)
        if relative.is_absolute() or ".." in relative.parts:
            raise ValueError(f"replay capsule {label} path is unsafe")
        unresolved = repository_root / relative
        if any(parent.is_symlink() for parent in (unresolved, *unresolved.parents)
                if parent == repository_root or repository_root in parent.parents):
            raise ValueError(f"replay capsule {label} contains a symlink component")
        target = unresolved.resolve(strict=True)
        if target != repository_root and repository_root not in target.parents:
            raise ValueError(f"replay capsule {label} escapes the repository")
        return target

    capsule_parent = capsule_source(capsule.get("parent_path"), "parent manifest")
    registered_parent = Path(entry.get("parent_manifest_path", "")).resolve(strict=True)
    if capsule_parent != registered_parent:
        raise ValueError("registered parent manifest differs from replay capsule")
    record = journal.get("entries", {}).get(entry_id)
    result = record.get("result") if isinstance(record, dict) else None
    replay_ref = result.get("replay_capsule") if isinstance(result, dict) else None
    if (not isinstance(record, dict) or record.get("state") != "archive_pending_validation"
            or not isinstance(result, dict) or result.get("cleanup_open") is not False
            or not isinstance(replay_ref, dict)
            or replay_ref.get("sha256") != capsule_sha256
            or Path(replay_ref.get("path", "")).resolve(strict=True) != capsule_path.resolve(strict=True)):
        raise ValueError("campaign journal does not bind this capsule to a closed archive-pending entry")
    result_paths = capsule.get("result_paths")
    child_paths = capsule.get("child_paths")
    if (not isinstance(result_paths, dict) or not isinstance(child_paths, dict)
            or set(result_paths) != set(capsule_runs) or set(child_paths) != set(capsule_runs)):
        raise ValueError("replay capsule result roots do not match its registered provider set")
    for provider in capsule_runs:
        for mapping, label in ((result_paths, "result"), (child_paths, "child manifest")):
            target = capsule_source(mapping[provider], label)
            try:
                target.relative_to(results_root)
            except ValueError as exc:
                raise ValueError(f"replay capsule {label} is outside the registered stage results root") from exc
    return entry_id, results_root


def _read_replay_quota_evidence(path: Path, expected_sha256: str) -> dict[str, Any]:
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        raise ValueError("fresh quota evidence must be a regular non-symlink file")
    content = path.read_bytes()
    if hashlib.sha256(content).hexdigest() != expected_sha256:
        raise ValueError("fresh quota evidence differs from its separately bound SHA-256")
    document = json.loads(content, object_pairs_hook=_object, parse_constant=_constant)
    fields = ("measured_free_bytes", "measured_at", "metadata_headroom_bytes",
        "projected_other_growth_bytes", "reserve_bytes")
    if (not isinstance(document, dict) or any(key not in document for key in fields)
            or any(type(document[key]) is not int or document[key] <= 0
                for key in ("measured_free_bytes", "metadata_headroom_bytes",
                    "projected_other_growth_bytes", "reserve_bytes"))
            or not isinstance(document["measured_at"], str)):
        raise ValueError("quota evidence must bind measured bytes/time, metadata, other growth, and reserve")
    return document


def preview_lifecycle(*, config_path: Path, repository_root: Path,
                       schedule_path: Path | None, row_id: str | None,
                       cost_inputs_path: Path, now: datetime | None = None) -> dict[str, Any]:
    """Inspect one selected row without reserving, registering or invoking a provider."""
    root = repository_root.resolve()
    config_path = config_path.resolve()
    resolved, _ = resolve_campaign(config_path, root)
    selected_entry = None
    reasons = list(resolved.launch_blockers)
    if schedule_path is not None:
        entries = load_schedule(schedule_path, config_paths={resolved.config_id: config_path}, repository_root=root)
        matches = [entry for entry in entries if entry.entry_id == row_id]
        if len(matches) != 1:
            reasons.append("selected_schedule_row_missing_or_ambiguous")
        else:
            selected_entry = matches[0]
            resolved, _ = resolve_campaign(config_path, root, schedule_entry=selected_entry)
    elif row_id is not None:
        reasons.append("schedule_row_requires_schedule_file")
    elif resolved.admission.requires_schedule:
        reasons.append("schedule_pending")
    costs = load_cost_inputs(cost_inputs_path)
    if costs.refresh_required:
        reasons.append("price_refresh_required")
    reasons.extend(("f11_reservation_not_evaluated", "paid_acceptance_prerequisites_not_evaluated",
                    "provider_expiry_not_registered", "complete_workflow_allowance_not_supplied"))
    return {
        "status": "inspectable" if selected_entry is not None or not resolved.admission.requires_schedule else "pending",
        "paid_eligible": False,
        "config_id": resolved.config_id,
        "experiment_id": resolved.experiment_id,
        "mode": str(resolved.mode),
        "selected_providers": [str(provider) for provider in resolved.selected_providers],
        "schedule_entry_id": selected_entry.entry_id if selected_entry else None,
        "cost_input": {"id": costs.cost_input_id, "sha256": costs.payload_sha256,
                       "prices_checked_on": str(costs.prices_checked_on),
                       "refresh_required": costs.refresh_required},
        "reason_codes": sorted(set(reasons)),
        "external_calls": 0,
    }


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="cloud-network-benchmark lifecycle")
    commands = parser.add_subparsers(dest="action", required=True)
    for name in ("preview", "run"):
        command = commands.add_parser(name)
        command.add_argument("--config", required=True, type=Path)
        command.add_argument("--schedule", type=Path)
        command.add_argument("--row-id")
        command.add_argument("--cost-inputs", required=True, type=Path)
        command.add_argument("--runtime-config", required=True, type=Path)
        command.add_argument("--format", choices=("human", "json"), default="human")
        if name == "run":
            command.add_argument("--results-root", required=True, type=Path)
            command.add_argument("--private-root", required=True, type=Path)
            command.add_argument("--controller-session", required=True)
            command.add_argument("--execution-scope", choices=("paid_request",), required=True)
            command.add_argument("--acceptance-plan-authority", type=Path)
            command.add_argument("--acceptance-plan-authority-sha256")
            command.add_argument("--acceptance-stage-id")
            command.add_argument("--acceptance-entry-id")
            command.add_argument("--acceptance-draft-sha256")
            command.add_argument("--acceptance-scope-sha256")
            command.add_argument("--acceptance-implementation-source-sha256")
            command.add_argument("--acceptance-config-sha256")
            command.add_argument("--acceptance-runtime-sha256")
            command.add_argument("--acceptance-schedule-sha256")
            command.add_argument("--acceptance-scheduled-start")
            command.add_argument("--calibration-plan-authority", type=Path)
            command.add_argument("--calibration-plan-authority-sha256")
            command.add_argument("--day-plan-authority", type=Path)
            command.add_argument("--day-plan-authority-sha256")
            command.add_argument("--week-plan-authority", type=Path)
            command.add_argument("--week-plan-authority-sha256")
            command.add_argument("--week-stage-id")
            command.add_argument("--week-entry-id")
            command.add_argument("--week-entry-config-sha256")
            command.add_argument("--week-entry-runtime-sha256")
            command.add_argument("--week-entry-schedule-sha256")
            command.add_argument("--week-scheduled-start")
            command.add_argument("--week-launch-at")
            command.add_argument("--week-campaign-scope-sha256")
            command.add_argument("--week-draft-sha256")
            command.add_argument("--week-financial-source", type=Path)
            command.add_argument("--week-financial-source-sha256")
            command.add_argument("--week-financial-freshness-receipt", type=Path)
            command.add_argument("--week-financial-freshness-receipt-sha256")
            command.add_argument("--week-source-transition-plan", type=Path)
            command.add_argument("--week-source-transition-plan-sha256")
    cleanup = commands.add_parser("cleanup")
    cleanup.add_argument("--recovery", required=True, type=Path)
    cleanup.add_argument("--runtime-config", type=Path,
        help="deprecated for cleanup; original source-bound settings come from the private recovery journal")
    cleanup.add_argument("--private-root", type=Path,
        help="deprecated for cleanup; original private paths come from the private recovery journal")
    cleanup.add_argument("--controller-session", required=True)
    cleanup.add_argument("--source-draft", type=Path,
        help="frozen F11 draft for a pre-provider initialization failure")
    cleanup.add_argument("--stage-id")
    cleanup.add_argument("--entry-id")
    cleanup.add_argument("--source-config", type=Path)
    cleanup.add_argument("--parent-manifest", type=Path)
    cleanup.add_argument("--original-session-id")
    cleanup.add_argument("--reservation-id")
    cleanup.add_argument("--format", choices=("human", "json"), default="human")
    recommendation = commands.add_parser("recommend-common-n")
    recommendation.add_argument("--validation-results", required=True, type=Path,
        help="JSON array of saved F08 calibration ValidationResult objects")
    recommendation.add_argument("--format", choices=("human", "json"), default="human")
    replay = commands.add_parser("replay-archives")
    replay.add_argument("--capsule", required=True, type=Path)
    replay.add_argument("--capsule-sha256", required=True)
    replay.add_argument("--runtime-config", required=True, type=Path)
    replay.add_argument("--restore-path", required=True, type=Path,
        help="current roomy destination; free space is checked again at restore time")
    replay.add_argument("--prune-verified-scratch", action="store_true",
        help="after valid replay and verified export, remove only generation-verified downloaded archive/native scratch")
    replay.add_argument("--quota-evidence", type=Path,
        help="fresh user-quota JSON receipt for opt-in pruning (must be measured within 15 minutes)")
    replay.add_argument("--quota-evidence-sha256",
        help="separate SHA-256 binding for --quota-evidence")
    replay.add_argument("--format", choices=("human", "json"), default="json")
    return parser


class CountingRunner:
    """Count actual command/copy dispatches, including failures and cleanup."""
    def __init__(self, delegate):
        self.delegate = delegate
        self.actions = []

    @property
    def supports_concurrent_commands(self):
        return bool(getattr(self.delegate, "supports_concurrent_commands", False))

    def run(self, request):
        self.actions.append(request.action_id)
        return self.delegate.run(request)

    def run_bounded_copy(self, request, destination, maximum_payload_bytes):
        self.actions.append(request.action_id)
        return self.delegate.run_bounded_copy(request,destination,maximum_payload_bytes)


def main(argv: Sequence[str] | None = None, *, cleanup_actions=None, reconcile=None,
         cleanup_runner=None, cleanup_utc_now=None, cleanup_monotonic_now=None, run_clock=None) -> int:
    parser = _parser()
    runner = None
    lifecycle = None
    initialized = None
    children = {}
    try:
        args = parser.parse_args(argv)
        if args.action in {"preview", "run"}:
            for path in (args.config, args.cost_inputs, args.runtime_config):
                if not path.is_file() or path.is_symlink():
                    raise ValueError(f"required local input is unavailable: {path.name}")
            resolved, _ = resolve_campaign(args.config, Path.cwd())
            transition_ref = None
            if args.action == "run":
                transition_values = (args.week_source_transition_plan,
                    args.week_source_transition_plan_sha256)
                if any(value is not None for value in transition_values):
                    if any(value is None for value in transition_values):
                        raise ValueError("WEEK source-transition command reference is incomplete")
                    transition_ref = {"path": str(args.week_source_transition_plan),
                        "sha256": args.week_source_transition_plan_sha256}
            runtime = load_runtime_config(args.runtime_config,
                selected_providers={str(provider) for provider in resolved.selected_providers},
                week_source_transition_ref=transition_ref)
            if args.action == "run":
                authority_args = (args.acceptance_plan_authority, args.acceptance_plan_authority_sha256,
                    args.acceptance_stage_id, args.acceptance_entry_id, args.acceptance_draft_sha256,
                    args.acceptance_scope_sha256, args.acceptance_implementation_source_sha256,
                    args.acceptance_config_sha256, args.acceptance_runtime_sha256,
                    args.acceptance_scheduled_start)
                if any(value is not None for value in authority_args):
                    if any(value is None for value in authority_args):
                        raise ValueError("acceptance plan authority command binding is incomplete")
                    if args.acceptance_entry_id not in {"V-S1", "V-S3"}:
                        raise ValueError("machine saved-plan authority is limited to S1/S3 entries")
                    runtime["acceptance_plan_authority"] = {"authority_ref": {
                        "path": str(args.acceptance_plan_authority), "sha256": args.acceptance_plan_authority_sha256,
                        "repository_root": str(Path.cwd())},
                        "stage_id": args.acceptance_stage_id, "entry_id": args.acceptance_entry_id,
                        "draft_sha256": args.acceptance_draft_sha256,
                        "scope_sha256": args.acceptance_scope_sha256,
                        "implementation_source_sha256": args.acceptance_implementation_source_sha256,
                        "config_sha256": args.acceptance_config_sha256,
                        "runtime_sha256": args.acceptance_runtime_sha256,
                        "schedule_sha256": args.acceptance_schedule_sha256,
                        "scheduled_start": args.acceptance_scheduled_start or None,
                        "repository_root": str(Path.cwd()), "private_root": str(args.private_root)}
                cal_args = (args.calibration_plan_authority,
                    args.calibration_plan_authority_sha256)
                if any(value is not None for value in cal_args):
                    if any(value is None for value in cal_args):
                        raise ValueError("CAL plan authority command binding is incomplete")
                    if runtime.get("workflow_profile") != "all_cloud_calibration_v1":
                        raise ValueError("CAL plan authority is limited to the all-cloud CAL profile")
                    from .calibration_plan_authority import _digest, AUTHORITY_TYPE
                    authority_path = Path(args.calibration_plan_authority)
                    if _digest(authority_path) != args.calibration_plan_authority_sha256:
                        raise ValueError("CAL plan authority changed before lifecycle start")
                    authority = json.loads(authority_path.read_text(encoding="utf-8"))
                    if authority.get("source_ref") != runtime.get("calibration_plan_authority_source"):
                        raise ValueError("CAL plan authority Source differs from the frozen runtime Source")
                    if (authority.get("config_sha256") != _digest(args.config)
                            or authority.get("runtime_sha256") != _digest(args.runtime_config)
                            or authority.get("entry_id") != "CAL-S1"
                            or authority.get("stage_id") != runtime.get("observer", {}).get("stage_id")):
                        raise ValueError("CAL plan authority differs from the launched config, runtime or stage")
                    runtime["calibration_plan_authority"] = {
                        "authority_type": AUTHORITY_TYPE,
                        "authority_ref": {"path": str(authority_path),
                            "sha256": args.calibration_plan_authority_sha256}}
                elif (runtime.get("calibration_plan_authority_source") is not None
                        or runtime.get("workflow_profile") == "all_cloud_calibration_v1"
                        and runtime.get("measurement_start_barrier", {}).get("start_policy") == "independent_ready"):
                    raise ValueError("source-bound automatic CAL must not fall back to manual plan review")
                day_args = (args.day_plan_authority, args.day_plan_authority_sha256)
                if any(value is not None for value in day_args):
                    if any(value is None for value in day_args):
                        raise ValueError("DAY plan authority command binding is incomplete")
                    if runtime.get("workflow_profile") not in {"diagnostic_day_26h_v1", "diagnostic_day_27h_v1"}:
                        raise ValueError("DAY plan authority is limited to the registered DAY profiles")
                    from .calibration_plan_authority import _digest, DAY_AUTHORITY_TYPE
                    authority_path = Path(args.day_plan_authority)
                    if _digest(authority_path) != args.day_plan_authority_sha256:
                        raise ValueError("DAY plan authority changed before lifecycle start")
                    authority = json.loads(authority_path.read_text(encoding="utf-8"))
                    if authority.get("source_ref") != runtime.get("day_plan_authority_source"):
                        raise ValueError("DAY plan authority Source differs from the frozen runtime Source")
                    if (authority.get("authority_type") != DAY_AUTHORITY_TYPE
                            or authority.get("config_sha256") != _digest(args.config)
                            or authority.get("runtime_sha256") != _digest(args.runtime_config)
                            or authority.get("entry_id") != "DAY"
                            or authority.get("stage_id") != runtime.get("observer", {}).get("stage_id")):
                        raise ValueError("DAY plan authority differs from the launched config, runtime or stage")
                    schedule_sha = _digest(args.schedule) if args.schedule is not None else None
                    if authority.get("schedule_sha256") != schedule_sha:
                        raise ValueError("DAY plan authority differs from the launched frozen schedule")
                    if args.schedule is not None:
                        matches = [row for row in load_schedule(args.schedule,
                            config_paths={resolved.config_id: args.config}, repository_root=Path.cwd())
                            if row.entry_id == args.row_id]
                        if len(matches) != 1 or authority.get("scheduled_start") != (
                                matches[0].scheduled_start.astimezone(timezone.utc).isoformat()):
                            raise ValueError("DAY plan authority differs from the launched schedule row")
                    runtime["day_plan_authority"] = {
                        "authority_type": DAY_AUTHORITY_TYPE,
                        "authority_ref": {"path": str(authority_path),
                            "sha256": args.day_plan_authority_sha256}}
                elif (runtime.get("day_plan_authority_source") is not None
                        or runtime.get("workflow_profile") in {"diagnostic_day_26h_v1", "diagnostic_day_27h_v1"}
                        and runtime.get("measurement_start_barrier", {}).get("start_policy") == "independent_ready"):
                    raise ValueError("source-bound automatic DAY must not fall back to manual plan review")
            if args.action == "run":
                week_values = (args.week_plan_authority, args.week_plan_authority_sha256,
                    args.week_stage_id, args.week_entry_id, args.week_entry_config_sha256,
                    args.week_entry_runtime_sha256, args.week_entry_schedule_sha256,
                    args.week_scheduled_start, args.week_campaign_scope_sha256, args.week_launch_at,
                    args.week_draft_sha256, args.week_financial_source,
                    args.week_financial_source_sha256)
                if any(value is not None for value in week_values):
                    if (args.action != "run" or any(value is None for value in week_values)
                            or not args.week_entry_id.startswith("M-S")
                            or ((args.week_financial_freshness_receipt is None)
                                != (args.week_financial_freshness_receipt_sha256 is None))):
                        raise ValueError("WEEK plan authority requires a complete original-entry lifecycle binding")
                    authority_path = args.week_plan_authority.absolute()
                    if (authority_path.is_symlink() or not authority_path.is_file()
                            or hashlib.sha256(authority_path.read_bytes()).hexdigest() != args.week_plan_authority_sha256):
                        raise ValueError("WEEK campaign authority is missing or changed")
                    authority_doc = json.loads(authority_path.read_text(encoding="utf-8"))
                    freshness_policy = authority_doc.get("financial_freshness_policy")
                    from .week_plan_authority import (FINANCIAL_FRESHNESS_POLICY,
                        FROZEN_REVIEWED_WEEK_PRICE_POLICY)
                    frozen_review = (isinstance(freshness_policy, dict)
                        and freshness_policy.get("policy_id") == FROZEN_REVIEWED_WEEK_PRICE_POLICY)
                    dynamic_freshness = (isinstance(freshness_policy, dict)
                        and freshness_policy.get("policy_id") == FINANCIAL_FRESHNESS_POLICY)
                    if (authority_doc.get("authority_type") != "paired-week-full-campaign-v2"
                            or not (frozen_review or dynamic_freshness)):
                        raise ValueError("WEEK machine authority requires an explicit reviewed-price or freshness policy")
                    receipt_path = args.week_financial_freshness_receipt
                    receipt_sha = args.week_financial_freshness_receipt_sha256
                    from .week_plan_authority import _ledger_source_identity
                    ledger_source_identity = _ledger_source_identity(
                        runtime.get("ledger", {}).get("path", ""),
                        runtime.get("ledger", {}).get("scope_id", ""))
                    lifetime = int(resolved.admission.lifetime_cap_seconds)
                    validation_now = (run_clock.utc_now() if hasattr(run_clock, "utc_now")
                        else run_clock() if callable(run_clock) else datetime.now(timezone.utc))
                    end = validation_now + timedelta(seconds=lifetime)
                    if frozen_review:
                        if receipt_path is not None or receipt_sha is not None:
                            raise ValueError("frozen-reviewed WEEK authority does not permit a manufactured freshness receipt")
                        receipt_ref = None
                        from .financial_controls import FinancialAuthorization, Source
                        from .week_plan_authority import validate_frozen_reviewed_price_policy
                        card_source = Source(path=str(args.week_financial_source.absolute()),
                            sha256=args.week_financial_source_sha256)
                        card = FinancialAuthorization.model_validate(card_source.json())
                        validate_frozen_reviewed_price_policy(freshness_policy, authority=authority_doc,
                            card=card, now=validation_now,
                            end=datetime.fromisoformat(authority_doc["validity_utc"]["not_after_utc"].replace("Z", "+00:00")))
                    else:
                        expected_receipt = Path(freshness_policy.get("receipt_directory", "")) / f"{args.week_entry_id}.json"
                        if (receipt_path is None or receipt_sha is None
                                or receipt_path.absolute() != expected_receipt.absolute()
                                or receipt_path.is_symlink() or not receipt_path.is_file()
                                or hashlib.sha256(receipt_path.read_bytes()).hexdigest() != receipt_sha):
                            raise ValueError("WEEK authority requires the exact source-bound receipt for this original entry")
                        from .week_plan_authority import validate_financial_freshness_receipt
                        frozen_entry = next((row for row in authority_doc.get("campaign_entries", [])
                            if isinstance(row, dict) and row.get("entry_id") == args.week_entry_id), None)
                        if (frozen_entry is None or frozen_entry.get("scheduled_start") != args.week_scheduled_start
                                or frozen_entry.get("launch_at") != args.week_launch_at):
                            raise ValueError("WEEK launch and measurement anchors differ from the frozen original entry")
                        authority_context = {"path": str(authority_path),
                            "sha256": args.week_plan_authority_sha256, "stage_id": args.week_stage_id,
                            "entry_id": args.week_entry_id, "campaign_scope_sha256": args.week_campaign_scope_sha256,
                            "draft_sha256": args.week_draft_sha256,
                            "financial_source_path": str(args.week_financial_source.absolute()),
                            "financial_source_sha256": args.week_financial_source_sha256,
                            "cost_input_sha256": authority_doc.get("cost_input_sha256"),
                            "approved_project_ceiling_eur": authority_doc.get("approved_project_ceiling_eur"),
                            "workflow_lifetime_cap_seconds": authority_doc.get("workflow_lifetime_cap_seconds"),
                            "ledger_source_identity": ledger_source_identity,
                            "financial_freshness_policy": freshness_policy}
                        validate_financial_freshness_receipt(receipt_path=receipt_path,
                            receipt_sha256=receipt_sha, authority_ref=authority_context,
                            entry_id=args.week_entry_id, now=datetime.now(timezone.utc), end=end)
                        receipt_ref = {"path": str(receipt_path.absolute()), "sha256": receipt_sha,
                            "entry_id": args.week_entry_id}
                    if (hashlib.sha256(args.config.read_bytes()).hexdigest() != args.week_entry_config_sha256
                            or hashlib.sha256(args.runtime_config.read_bytes()).hexdigest() != args.week_entry_runtime_sha256
                            or args.schedule is None or args.schedule.is_symlink() or not args.schedule.is_file()
                            or hashlib.sha256(args.schedule.read_bytes()).hexdigest() != args.week_entry_schedule_sha256
                            or args.row_id != args.week_entry_id
                            or not isinstance(args.week_scheduled_start, str)):
                        raise ValueError("WEEK lifecycle inputs differ from the frozen original entry")
                    runtime["week_plan_authority"] = {"path": str(authority_path),
                        "sha256": args.week_plan_authority_sha256,
                        "authority_id": authority_doc.get("authority_id"),
                        "batch_id": authority_doc.get("batch_id"), "stage_id": args.week_stage_id,
                        "entry_id": args.week_entry_id, "config_sha256": args.week_entry_config_sha256,
                        "runtime_sha256": args.week_entry_runtime_sha256,
                        "schedule_sha256": args.week_entry_schedule_sha256,
                        "scheduled_start": args.week_scheduled_start,
                        "launch_at": args.week_launch_at,
                        "campaign_scope_sha256": args.week_campaign_scope_sha256,
                        "draft_sha256": args.week_draft_sha256,
                        "financial_source_path": str(args.week_financial_source.absolute()),
                        "financial_source_sha256": args.week_financial_source_sha256,
                        "cost_input_sha256": authority_doc.get("cost_input_sha256"),
                        "approved_project_ceiling_eur": authority_doc.get("approved_project_ceiling_eur"),
                        "workflow_lifetime_cap_seconds": authority_doc.get("workflow_lifetime_cap_seconds"),
                        "ledger_source_identity": ledger_source_identity,
                        "financial_freshness_policy": freshness_policy,
                        "financial_freshness_receipt_path": receipt_ref["path"] if receipt_ref else None,
                        "financial_freshness_receipt_sha256": receipt_ref["sha256"] if receipt_ref else None,
                        "financial_end_utc": end.isoformat() if freshness_policy is not None else None}
                    # The frozen campaign authority carries the exact paid card
                    # reviewed at activation. Bind that source into the lifecycle
                    # admission request; the original runtime snapshot intentionally
                    # remains immutable and cannot contain a card created afterward.
                    _bind_week_financial_authorization(runtime,
                        source_path=args.week_financial_source.absolute(),
                        source_sha256=args.week_financial_source_sha256,
                        evidence_id=f"week-machine-authority:{args.week_plan_authority_sha256}",
                        authority_ref=runtime["week_plan_authority"], receipt_ref=receipt_ref)
            report = preview_lifecycle(config_path=args.config, repository_root=Path.cwd(),
                schedule_path=args.schedule, row_id=args.row_id, cost_inputs_path=args.cost_inputs,
                now=datetime.now(timezone.utc))
            if args.action == "run":
                try:
                    initialized, children = load_initialized_campaign(
                        runtime["initialized_campaign_manifest"], repository_root=Path.cwd(),
                        config_path=args.config, schedule_path=args.schedule)
                    if initialized.config_id != resolved.config_id or initialized.mode != resolved.mode:
                        raise ValueError("initialized campaign identity differs from the selected config")
                    if set(children) != {str(provider) for provider in resolved.selected_providers}:
                        raise ValueError("initialized provider set differs from the selected campaign")
                except (OSError, ValueError) as exc:
                    report.update(status="rejected", reason_codes=sorted(set(report["reason_codes"] +
                        ["initialized_campaign_unavailable_or_mismatched"])), detail=str(exc),
                        execution_scope=args.execution_scope, external_calls=0)
                    print(json.dumps(report, indent=2, sort_keys=True) if args.format == "json" else
                          "Lifecycle run rejected: initialized campaign identity is unavailable or mismatched.")
                    return 1
                from .contracts.execution import SubprocessCommandRunner
                from .lifecycle_runtime import build_runtime
                from .orchestration import run_lifecycle
                from .lifecycle_projection import finalize_production_batch

                class Clock:
                    @staticmethod
                    def monotonic():
                        return time.monotonic()

                    @staticmethod
                    def utc_now():
                        return datetime.now(timezone.utc)

                costs = load_cost_inputs(args.cost_inputs)
                selected_campaign, _ = resolve_campaign(args.config, Path.cwd(),
                    schedule_entry=(None if args.schedule is None else
                        next((entry for entry in load_schedule(args.schedule,
                            config_paths={resolved.config_id: args.config}, repository_root=Path.cwd())
                            if entry.entry_id == args.row_id), None)))
                runner, clock = CountingRunner(SubprocessCommandRunner()), (run_clock or Clock())
                built = build_runtime(campaign=selected_campaign, parent=initialized,
                    children=children, costs=costs, runtime=runtime,
                    controller_session_id=args.controller_session, runner=runner, clock=clock,
                    private_root=args.private_root, repository_root=Path.cwd())
                lifecycle = run_lifecycle(ledger=built["ledger"],
                    reservation_request=built["request"], admission_plan=built["plan"],
                    allowance=built["allowance"], workflow_factory=built["workflow_factory"],
                    clock=clock, recovery_path=built["recovery_path"],
                    recovery_factory=built["recovery_factory"])
                validations = {}
                finalization_failure = None
                replay_capsule = None
                archive_pending = bool(runtime.get("archive_sink"))
                if lifecycle.provider_results and lifecycle.reservation_evidence is not None:
                    try:
                        if archive_pending:
                            from .archive_replay import write_batch_replay_capsule
                            archives = {}
                            result_roots = {}
                            child_manifest_paths = {}
                            week_authority = runtime.get("week_plan_authority")
                            mode_value = getattr(resolved.mode, "value", resolved.mode)
                            week_provider_export = (
                                mode_value == "short_study"
                                and isinstance(week_authority, dict)
                                and week_authority.get("authority_id")
                                and week_authority.get("sha256")
                                and week_authority.get("stage_id") == args.week_stage_id
                                and week_authority.get("entry_id") == args.week_entry_id
                                and set(runtime.get("providers", {})) == set(lifecycle.provider_results)
                                and set(children) == set(lifecycle.provider_results))
                            cleanup_closed = all(item.cleanup_state in {"succeeded", "not_required"}
                                for item in lifecycle.provider_results.values())
                            for provider, provider_result in lifecycle.provider_results.items():
                                retrieve = provider_result.values.get("retrieve")
                                retrieval = getattr(retrieve, "evidence", None)
                                receipt = getattr(retrieval, "archive_status", None)
                                if isinstance(receipt, dict) and receipt.get("status") == "verified":
                                    archives[provider] = receipt
                                    child_ref = next(row for row in initialized.child_runs
                                        if str(row.provider) == provider)
                                    child_path = Path(child_ref.manifest_path)
                                    result_root = Path(child_ref.result_path)
                                    if not child_path.is_absolute(): child_path = Path.cwd() / child_path
                                    if not result_root.is_absolute(): result_root = Path.cwd() / result_root
                                    child_manifest_paths[provider] = child_path.resolve(strict=True)
                                    result_roots[provider] = result_root.resolve(strict=True)
                            partial_week = set(archives) != set(lifecycle.provider_results)
                            if partial_week and not week_provider_export:
                                raise ValueError("archive sink did not return a verified complete provider receipt")
                            if partial_week and not cleanup_closed:
                                raise ValueError("partial provider archive requires the validated full WEEK authority and closed cleanup for every provider")
                            if not archives:
                                raise ValueError("archive sink returned no verified provider archive")
                            if set(lifecycle.provider_results) != set(children):
                                raise ValueError("provider archive set differs from the initialized campaign run set")
                            if not cleanup_closed:
                                raise ValueError("archive replay requires closed cleanup for every selected provider")
                            capsule_root = Path(runtime["archive_sink"]["archive_root"]) / "replay-capsules"
                            capsule_root.mkdir(parents=True, exist_ok=True)
                            capsule_path = capsule_root / f"{initialized.campaign_id}-{lifecycle.reservation_evidence.reservation_id.value}.json"
                            replay_capsule = write_batch_replay_capsule(capsule_path,
                                archives=archives, parent_manifest_path=runtime["initialized_campaign_manifest"],
                                child_manifest_paths=child_manifest_paths,
                                result_roots=result_roots, provider_results=lifecycle.provider_results,
                                reservation=lifecycle.reservation_evidence, repository_root=Path.cwd(),
                                maximum_capsule_bytes=runtime["archive_sink"]["maximum_capsule_bytes"],
                                results_root=Path(args.results_root).resolve(strict=True),
                                allow_partial_week=bool(partial_week and week_provider_export))
                        else:
                            validations = finalize_production_batch(
                                parent_path=runtime["initialized_campaign_manifest"], children=children,
                                parent=initialized, lifecycle=lifecycle, repository_root=Path.cwd())
                    except (OSError, ValueError) as exc:
                        finalization_failure = {"category":"post_cleanup_validation_failed","message":str(exc)}
                data_valid = bool(validations) and all(
                    value[0].validation_status.data_validity == "valid"
                    for value in validations.values())
                unevaluated = {"f11_reservation_not_evaluated", "paid_acceptance_prerequisites_not_evaluated",
                    "provider_expiry_not_registered", "complete_workflow_allowance_not_supplied"}
                report.update(status=("archive_pending_validation" if replay_capsule and (lifecycle.completed
                        or bool(replay_capsule.get("week_partial"))) else
                    "complete" if lifecycle.completed and data_valid else
                    "rejected" if lifecycle.admission_status != "reserved" else "failed"),
                    reason_codes=sorted((({"post_cleanup_validation_failed"} if finalization_failure else set()) | set(lifecycle.admission_reasons)
                        | ({lifecycle.primary_failure} if lifecycle.primary_failure else set()))
                        | (set(report["reason_codes"]) - unevaluated)),
                    execution_scope=args.execution_scope, campaign_id=initialized.campaign_id,
                    run_ids={k: v.run_id for k, v in children.items()},
                    admission_status=lifecycle.admission_status,
                    registration_gate_started_monotonic=lifecycle.registration_gate_started_monotonic,
                    reservation_id=(lifecycle.reservation_evidence.reservation_id.value
                        if lifecycle.reservation_evidence is not None else None),
                    providers={provider: {"execution_state": item.execution_state,
                        "cleanup_state": item.cleanup_state, "primary_failure": item.primary_failure,
                        "stage_diagnostics": item.stage_diagnostics,
                        "prepare_failure_evidence": _prepare_failure_projection(
                            children[provider].run_id, provider, item.values.get("prepare"))
                            if provider in children else None,
                        "measurement_failure_evidence": _measurement_failure_projection(
                            children[provider].run_id, provider, item.values.get("measure"))
                            if provider in children else None,
                        "close_failure_evidence": _close_failure_projection(
                            children[provider].run_id, provider, item.values.get("close"))
                            if provider in children else None,
                        "retrieve_failure_evidence": _retrieve_failure_projection(
                            children[provider].run_id, provider, item.values.get("retrieve"))
                            if provider in children else None,
                        "archive_status": _archive_status_projection(item),
                        "secondary_failures": item.secondary_failures,
                        "validation_status": (validations[provider][0].validation_status.model_dump(mode="json")
                            if provider in validations else None)}
                        for provider, item in lifecycle.provider_results.items()},
                    finalization_failure=finalization_failure,
                    replay_capsule=replay_capsule,
                    external_calls=len(runner.actions))
                print(json.dumps(report, indent=2, sort_keys=True) if args.format == "json" else
                      f"Lifecycle run {report['status']}; admission: {report['admission_status']}; external calls: {report['external_calls']}",
                      file=sys.stdout if report["status"] in {"complete", "archive_pending_validation"} else sys.stderr)
                return 0 if report["status"] in {"complete", "archive_pending_validation"} else 1
            print(json.dumps(report, indent=2, sort_keys=True) if args.format == "json" else
                  f"Lifecycle preview: {report['status']}; paid eligible: no; external calls: 0")
            return 0 if report["status"] != "invalid" else 2
        if args.action == "recommend-common-n":
            if not args.validation_results.is_file() or args.validation_results.is_symlink():
                raise ValueError("validation results must be a regular non-symlink file")
            payload = json.loads(args.validation_results.read_text(encoding="utf-8"))
            if not isinstance(payload, list):
                raise ValueError("validation results must be a JSON array")
            recommendation = recommend_calibration_common_n(payload)
            report = {"status": "recommended" if recommendation.common_n.value is not None else "pending",
                "common_n": recommendation.common_n.model_dump(mode="json"),
                "plateau_found": recommendation.plateau_found.model_dump(mode="json"),
                "provider_medians_gbps": recommendation.provider_medians_gbps,
                "qualifying_ratios": recommendation.qualifying_ratios,
                "source_campaign_id": recommendation.source_campaign_id.model_dump(mode="json"),
                "source_run_ids": list(recommendation.source_run_ids),
                "source_sha256": recommendation.source_sha256.model_dump(mode="json"),
                "reason": recommendation.unavailable_reason,
                "config_mutated": False}
            print(json.dumps(report, indent=2, sort_keys=True) if args.format == "json" else
                  (f"Recommended common N: {recommendation.common_n.value}" if recommendation.common_n.value is not None
                   else f"Common N pending: {recommendation.unavailable_reason}"))
            return 0 if recommendation.common_n.value is not None else 1
        if args.action == "replay-archives":
            if not args.runtime_config.is_file() or args.runtime_config.is_symlink():
                raise ValueError("runtime config must be a regular non-symlink file")
            runtime = load_runtime_config(args.runtime_config)
            sink = runtime.get("archive_sink")
            if sink is None:
                raise ValueError("runtime config has no archive sink")
            observer = runtime.get("observer")
            if not isinstance(observer, dict):
                raise ValueError("archive replay requires the registered observer entry identity")
            entry_id, results_root = _verified_replay_entry(capsule_path=args.capsule,
                capsule_sha256=args.capsule_sha256, observer=observer,
                repository_root=Path.cwd())
            replay_options = {}
            if args.prune_verified_scratch:
                if args.quota_evidence is None or not args.quota_evidence_sha256:
                    raise ValueError("opt-in replay pruning requires --quota-evidence and --quota-evidence-sha256")
                if not re.fullmatch(r"[a-f0-9]{64}", args.quota_evidence_sha256):
                    raise ValueError("quota evidence SHA-256 must be a lowercase SHA-256 digest")
                quota = _read_replay_quota_evidence(args.quota_evidence, args.quota_evidence_sha256)
                if quota["reserve_bytes"] < int(sink["minimum_controller_free_bytes"]):
                    raise ValueError("fresh quota reserve is below the frozen runtime controller minimum")
                replay_options = {"prune_verified_scratch": True,
                    "closed_export_entry_id": entry_id,
                    "closed_export_results_root": results_root,
                    "controller_quota_free_bytes": quota["measured_free_bytes"],
                    "controller_quota_evidence_path": args.quota_evidence,
                    "controller_quota_evidence_sha256": args.quota_evidence_sha256,
                    "metadata_headroom_bytes": quota["metadata_headroom_bytes"],
                    "projected_other_growth_bytes": quota["projected_other_growth_bytes"],
                    "minimum_free_bytes": quota["reserve_bytes"]}
            elif args.quota_evidence is not None or args.quota_evidence_sha256 is not None:
                raise ValueError("quota evidence arguments require --prune-verified-scratch")
            from .gcs_archive import google_cloud_storage_backend
            from .archive_replay import restore_and_finalize_batch_capsule
            output = restore_and_finalize_batch_capsule(capsule_path=args.capsule,
                expected_capsule_sha256=args.capsule_sha256,
                backend=None, backend_factory=lambda: google_cloud_storage_backend(sink), bucket=sink["bucket"],
                archive_staging_root=sink["staging_directory"],
                materialization_root=args.restore_path, repository_root=Path.cwd(),
                maximum_part_bytes=sink["maximum_staging_bytes"],
                approved_results_root=results_root,
                minimum_free_bytes=replay_options.get("minimum_free_bytes",
                    sink["minimum_controller_free_bytes"]), **{key: value for key, value in replay_options.items()
                        if key != "minimum_free_bytes"})
            print(json.dumps(output, indent=2, sort_keys=True))
            return 0 if output["status"] == "replayed" else 1
        # Cleanup is rebuilt only from the private recovery journal, its saved
        # source-bound provider settings and the original F11 ledger reference.
        if not args.recovery.is_file() or args.recovery.is_symlink():
            raise ValueError("recovery reference must be a regular non-symlink file")
        if cleanup_actions is not None and reconcile is not None:
            from .orchestration import cleanup_lifecycle
            result = cleanup_lifecycle(args.recovery, current_session_id=args.controller_session,
                cleanup_actions=cleanup_actions, reconcile=reconcile)
        else:
            from .orchestration import SavedLifecycleRecovery
            from .lifecycle_cleanup import CleanupClock, build_cleanup_runtime
            from .contracts.execution import SubprocessCommandRunner
            recovery = SavedLifecycleRecovery.validate_unique(
                json.loads(args.recovery.read_text(encoding="utf-8")))
            clock = CleanupClock()
            runner = CountingRunner(cleanup_runner or SubprocessCommandRunner())
            source_values = (args.source_draft, args.stage_id, args.entry_id, args.source_config,
                args.runtime_config, args.parent_manifest, args.original_session_id, args.reservation_id)
            if any(value is not None for value in source_values):
                if any(value is None for value in source_values):
                    raise ValueError("source-bound precreation cleanup requires all frozen identity arguments")
                from .precreation_cleanup import run_precreation_cleanup
                result = run_precreation_cleanup(draft_path=args.source_draft,
                    stage_id=args.stage_id, entry_id=args.entry_id,
                    config_path=args.source_config, runtime_path=args.runtime_config,
                    parent_manifest_path=args.parent_manifest, recovery_path=args.recovery,
                    repository_root=Path.cwd(), current_session_id=args.controller_session,
                    original_session_id=args.original_session_id, reservation_id=args.reservation_id,
                    runner=runner, utc_now=cleanup_utc_now or clock.utc_now,
                    monotonic_now=cleanup_monotonic_now or clock.monotonic)
            else:
                result = build_cleanup_runtime(recovery_path=args.recovery, recovery=recovery,
                    current_session_id=args.controller_session,
                    runner=runner,
                    utc_now=cleanup_utc_now or clock.utc_now,
                    monotonic_now=cleanup_monotonic_now or clock.monotonic)
        report = {"status": "complete" if result.complete else "blocked",
                "execution": "not_resumed", "cleanup": "complete" if result.complete else "incomplete",
                "attempt_id": result.attempt_id,
                "original_session_id": result.original_session_id,
                "current_session_id": result.current_session_id,
                "providers": {provider: {key: value for key, value in item.items()
                    if key in {"cleanup", "reconciled", "absence_proved", "billable_resources_present",
                               "cleanup_open", "billing_final", "incurred_usd", "errors", "launch_blocked", "reason",
                               "acceptance_failed", "cleanup_timing_status", "cleanup_timing_failure"}}
                    for provider, item in result.providers.items()},
                "external_calls": len(runner.actions) if runner is not None else 0}
        print(json.dumps(report, indent=2, sort_keys=True) if args.format == "json" else
                  f"Cleanup {report['status']}: execution was not resumed.",
                  file=sys.stdout if result.complete else sys.stderr)
        return 0 if result.complete else 1
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        error_report = {"status":"failed" if lifecycle is not None else "invalid",
            "reason_codes":["lifecycle_reporting_failed" if lifecycle is not None else "invalid_lifecycle_request"],
            "error":str(exc),"external_calls":len(runner.actions) if runner is not None else 0}
        if lifecycle is not None:
            error_report.update(primary_failure=lifecycle.primary_failure,
                registration_gate_started_monotonic=lifecycle.registration_gate_started_monotonic,
                campaign_id=initialized.campaign_id,run_ids={key:value.run_id for key,value in children.items()},
                providers={key:{"execution_state":value.execution_state,"cleanup_state":value.cleanup_state,
                    "primary_failure":value.primary_failure,"secondary_failures":value.secondary_failures,
                    "stage_diagnostics":value.stage_diagnostics,
                    "prepare_failure_evidence":_prepare_failure_projection(
                        children[key].run_id,key,value.values.get("prepare")) if key in children else None,
                    "measurement_failure_evidence":_measurement_failure_projection(
                        children[key].run_id,key,value.values.get("measure")) if key in children else None,
                    "close_failure_evidence":_close_failure_projection(
                        children[key].run_id,key,value.values.get("close")) if key in children else None,
                    "retrieve_failure_evidence":_retrieve_failure_projection(
                        children[key].run_id,key,value.values.get("retrieve")) if key in children else None,
                    "archive_status":_archive_status_projection(value)}
                    for key,value in lifecycle.provider_results.items()})
        print(json.dumps(error_report,sort_keys=True),file=sys.stderr)
        return 1 if lifecycle is not None else 2


if __name__ == "__main__":
    raise SystemExit(main())
