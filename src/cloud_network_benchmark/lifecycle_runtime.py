"""Strict, source-bound F09 runtime configuration loading."""
from __future__ import annotations

import json
import hashlib
import math
import os
import re
import shutil
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping


def _bind_actual_week_reservation_expiry(runtime: dict[str, Any], reservation: Any) -> None:
    """Require the real F11 expiry to fit the frozen slot before provider setup."""
    authority_ref = runtime.get("week_plan_authority")
    if not isinstance(authority_ref, dict):
        return
    from .week_plan_authority import entry_cleanup_horizon
    path = Path(str(authority_ref.get("path", ""))).absolute()
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != authority_ref.get("sha256"):
        raise ValueError("WEEK authority changed before provider workflow construction")
    authority = json.loads(raw)
    entry_id = authority_ref.get("entry_id")
    entry = next((row for row in authority.get("campaign_entries", [])
        if isinstance(row, dict) and row.get("entry_id") == entry_id), None)
    if entry is None:
        raise ValueError("WEEK reservation is outside the frozen original campaign")
    cap = authority_ref.get("workflow_lifetime_cap_seconds")
    if type(cap) is not int or cap <= 0 or entry.get("workflow_lifetime_cap_seconds") != cap:
        raise ValueError("WEEK reservation lifetime differs from its frozen authority")
    started = reservation.cap_started_at.value
    expiry = reservation.expires_at.value
    launch_at = datetime.fromisoformat(entry["launch_at"].replace("Z", "+00:00"))
    if (started.tzinfo is None or expiry.tzinfo is None or started < launch_at
            or expiry - started != timedelta(seconds=cap)):
        raise ValueError("actual F11 reservation does not preserve the approved cap from its real start")
    horizon = entry_cleanup_horizon(authority, str(entry_id))
    if expiry > horizon:
        raise ValueError("actual F11 reservation expiry exceeds the original WEEK slot cleanup horizon")
    authority_ref["financial_end_utc"] = expiry.isoformat()


def _object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate runtime configuration key: {key}")
        result[key] = value
    return result


def _constant(value: str) -> None:
    raise ValueError(f"non-finite JSON number is forbidden: {value}")


def _plan_review_timeout_seconds(options: dict[str, Any], workflow_profile: str | None) -> int:
    """Resolve source-configured review time while preserving existing defaults."""
    value = options.get("plan_review_timeout_seconds", 50 if workflow_profile else 0)
    if type(value) is not int or not 0 <= value <= 600:
        raise ValueError("plan_review_timeout_seconds must be an integer in 0..600")
    if workflow_profile is not None and value == 0:
        raise ValueError("plan_review_timeout_seconds must be positive for profiled runtime")
    return value


def _observer_progress_callback(observer_config: dict[str, Any] | None):
    if observer_config is None:
        return None
    from .observer_publisher import (invalidate_runtime_observer_snapshot,
        publish_runtime_observer_snapshot)

    def publish(deployment, pair, connection, bootstrap, diagnostics, progress):
        try:
            return publish_runtime_observer_snapshot(observer_config, deployment=deployment,
                pair=pair, connection=connection, bootstrap=bootstrap,
                diagnostics=diagnostics, progress=progress)
        except Exception as exc:
            # Observer publication is read-only side evidence. An incomplete
            # receipt invalidates the snapshot and leaves health unknown.
            try:
                invalidate_runtime_observer_snapshot(observer_config, participant=(
                    observer_config.get("entry_id"),
                    getattr(deployment.provider, "value", deployment.provider), deployment.run_id))
            except Exception:
                pass
            return {"status": "incomplete", "error_type": type(exc).__name__}
    return publish


def _post_provision_seconds(allowance: Any) -> float:
    """Bound remaining work after registration and the reserved VM provision phase."""
    remaining = float(allowance.total_seconds) - float(allowance.registration_seconds) - float(allowance.provision_seconds)
    if not math.isfinite(remaining) or remaining < 0:
        raise ValueError("F11 post-provision remainder is invalid")
    return remaining


def _keys(value: Any, expected: set[str], label: str) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != expected:
        raise ValueError(f"{label} must contain exactly: {', '.join(sorted(expected))}")
    return value


def _source_path(root: Path, value: Any, label: str, *, must_exist: bool = True) -> Path:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a nonempty source path")
    candidate = Path(value)
    if ".." in candidate.parts:
        raise ValueError(f"{label} cannot contain parent traversal")
    path = candidate if candidate.is_absolute() else root / candidate
    path = path.absolute()
    if any(part.is_symlink() for part in (path, *path.parents)):
        raise ValueError(f"{label} cannot traverse symlinks")
    if must_exist and (not path.is_file() or path.is_symlink()):
        raise ValueError(f"{label} must identify an existing regular non-symlink file")
    return path


def _validate_archive_staging_readiness(archive_sink: dict[str, Any]) -> None:
    """Fail before admission unless the configured one-part staging root is usable."""
    staging = Path(archive_sink["staging_directory"]).absolute()
    maximum_part = archive_sink["maximum_staging_bytes"]
    minimum_free = archive_sink["minimum_controller_free_bytes"]
    quota_free = archive_sink["controller_quota_free_bytes"]
    if (type(maximum_part) is not int or maximum_part <= 0
            or type(minimum_free) is not int or minimum_free < 0
            or type(quota_free) is not int or quota_free < 0):
        raise ValueError("archive staging readiness requires the original integer byte bounds")
    required_free = maximum_part + minimum_free
    if quota_free < required_free:
        raise OSError("controller staging quota is below the original part and headroom bound")
    try:
        if (staging.is_symlink() or not staging.is_dir()
                or staging.resolve(strict=True) != staging):
            raise ValueError("configured controller one-part staging directory is unavailable or traverses a symlink")
        if shutil.disk_usage(staging).free < required_free:
            raise OSError("controller staging free space is below the original part and headroom bound")
        descriptor = None
        probe_name = None
        try:
            descriptor, probe_name = tempfile.mkstemp(prefix=".cnb-staging-preflight-", dir=staging)
            probe = b"cnb staging readiness\n"
            if os.write(descriptor, probe) != len(probe):
                raise OSError("controller staging readiness probe was only partially written")
            os.fsync(descriptor)
            os.lseek(descriptor, 0, os.SEEK_SET)
            if os.read(descriptor, len(probe)) != probe:
                raise OSError("controller staging readiness probe did not read back exactly")
            os.close(descriptor)
            descriptor = None
            os.unlink(probe_name)
            probe_name = None
            directory_descriptor = os.open(staging, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                os.fsync(directory_descriptor)
            finally:
                os.close(directory_descriptor)
        finally:
            if descriptor is not None:
                os.close(descriptor)
            if probe_name is not None:
                os.unlink(probe_name)
    except (OSError, ValueError) as exc:
        if isinstance(exc, ValueError) and str(exc).startswith("configured controller"):
            raise
        if isinstance(exc, OSError) and "original part and headroom bound" in str(exc):
            raise
        raise OSError(f"controller archive staging readiness failed: {type(exc).__name__}") from exc


def _read_review_decision(path: Path) -> dict[str, Any]:
    """Read the provider review and verify its exact referenced source bytes."""
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict) or not isinstance(value.get("source_path"), str):
        raise ValueError("primary review must identify its source path and digest")
    declared = Path(value["source_path"])
    source = declared if declared.is_absolute() else path.parent / declared
    source = source.resolve(strict=True)
    if source.is_symlink() or not source.is_file() or hashlib.sha256(source.read_bytes()).hexdigest() != value.get("source_sha256"):
        raise ValueError("primary review source hash does not match its bytes")
    return value


def load_runtime_config(path: Path, *, selected_providers: set[str] | None = None,
                       allow_missing_approval_evidence: bool = False,
                       week_source_transition_ref: dict[str, str] | None = None) -> dict[str, Any]:
    """Load only the bounded F09 runtime vocabulary and resolve local references.

    This parser does not create credentials or grant admission. F11 still
    evaluates every referenced source and rejects missing paid prerequisites.
    """
    path = Path(path).absolute()
    if not path.is_file() or path.is_symlink() or any(parent.is_symlink() for parent in path.parents):
        raise ValueError("runtime configuration must be a regular non-symlink file")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_object,
                         parse_constant=_constant)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ValueError("runtime configuration is not valid UTF-8 JSON") from exc
    root_keys = {"schema_version", "initialized_campaign_manifest", "ledger", "allowance",
        "copy_retry_seconds", "access", "providers", "approval_refs"}
    optional_runtime_keys = {key for key in ("archive_sink", "post_measurement_barrier",
        "measurement_start_barrier", "observer", "workflow_profile", "dispatch_window_utc",
        "provider_registration_timeout_seconds", "plan_review_admission_path", "azure_auxiliary_cleanup",
        "calibration_plan_authority_source", "calibration_manual_review_fallback",
        "day_plan_authority_source", "day_manual_review_fallback", "day_checkpoint", "guest_free_space_preflight",
        "week_source_transition")
        if isinstance(raw, dict) and key in raw}
    root = _keys(raw, root_keys | optional_runtime_keys, "runtime config")
    if type(root["schema_version"]) is not int or root["schema_version"] != 1:
        raise ValueError("runtime configuration schema_version must be integer 1")
    transition_ref = root.get("week_source_transition")
    if week_source_transition_ref is not None:
        if transition_ref is not None:
            raise ValueError("WEEK transition must be supplied either in runtime bytes or in the command, not both")
        transition_ref = week_source_transition_ref
    if transition_ref is not None:
        transition_ref = _keys(transition_ref, {"path", "sha256"}, "week_source_transition")
        transition_path = _source_path(path.parent, transition_ref["path"],
            "week_source_transition.path")
        if hashlib.sha256(transition_path.read_bytes()).hexdigest() != transition_ref["sha256"]:
            raise ValueError("WEEK source-transition plan changed")
        from .week_plan_authority import current_implementation_source_sha256
        from .week_source_transition import validate_transition_plan
        source_root = Path(__file__).resolve().parents[2]
        validate_transition_plan(transition_path,
            executing_source_sha256=current_implementation_source_sha256(source_root))
        root["week_source_transition"] = {"path": str(transition_path),
            "sha256": transition_ref["sha256"]}
    root["initialized_campaign_manifest"] = _source_path(path.parent,
        root["initialized_campaign_manifest"], "initialized_campaign_manifest")
    ledger = _keys(root["ledger"], {"path", "scope_id", "initialize_if_missing"}, "ledger")
    ledger["path"] = _source_path(path.parent, ledger["path"], "ledger.path", must_exist=False)
    if not isinstance(ledger["scope_id"], str) or not ledger["scope_id"].strip():
        raise ValueError("ledger.scope_id must be nonempty")
    if type(ledger["initialize_if_missing"]) is not bool:
        raise ValueError("ledger.initialize_if_missing must be boolean")
    if type(root["copy_retry_seconds"]) not in {int, float} or not math.isfinite(root["copy_retry_seconds"]) or root["copy_retry_seconds"] <= 0:
        raise ValueError("copy_retry_seconds must be positive and finite")
    if "calibration_plan_authority_source" in root:
        from .calibration_plan_authority import validate_instruction_source
        source = _keys(root["calibration_plan_authority_source"], {"path", "sha256"},
            "CAL plan authority Source")
        source["path"] = str(_source_path(path.parent, source["path"],
            "calibration_plan_authority_source.path"))
        validate_instruction_source(source)
        if root.get("calibration_manual_review_fallback") is not False:
            raise ValueError("source-bound CAL requires manual plan review fallback to be explicitly disabled")
    elif root.get("calibration_manual_review_fallback") is not None:
        raise ValueError("CAL manual-review fallback marker requires the pinned Source 02")
    if "day_plan_authority_source" in root:
        from .financial_controls import Source, validate_day_directive_source
        source = _keys(root["day_plan_authority_source"], {"path", "sha256"},
            "DAY plan authority Source")
        source["path"] = str(_source_path(path.parent, source["path"],
            "day_plan_authority_source.path"))
        validate_day_directive_source(Source(**source))
        if (root.get("workflow_profile") not in {"diagnostic_day_26h_v1", "diagnostic_day_27h_v1"}
                or root.get("day_manual_review_fallback") is not False):
            raise ValueError("source-bound DAY plan authority requires the exact 26-hour profile and disabled manual fallback")
    elif root.get("day_manual_review_fallback") is not None:
        raise ValueError("DAY manual-review fallback marker requires the pinned direct source")
    if "guest_free_space_preflight" in root:
        preflight = _keys(root["guest_free_space_preflight"],
            {"minimum_free_bytes", "command_timeout_seconds"}, "guest free-space preflight")
        if (root.get("workflow_profile") != "diagnostic_day_27h_v1"
                or preflight["minimum_free_bytes"] != 17_381_195_776
                or preflight["command_timeout_seconds"] != 30):
            raise ValueError("guest free-space preflight is restricted to the exact DAY27 floor and timeout")
    elif root.get("workflow_profile") == "diagnostic_day_27h_v1":
        raise ValueError("diagnostic_day_27h_v1 requires guest free-space preflight")
    if "archive_sink" in root:
        sink_value = root["archive_sink"]
        sink_keys = {"bucket", "maximum_staging_bytes", "maximum_archive_bytes",
            "minimum_controller_free_bytes", "minimum_guest_free_bytes", "maximum_capsule_bytes",
            "controller_quota_free_bytes", "controller_quota_evidence_path",
            "controller_quota_evidence_sha256", "restore_path", "archive_root", "staging_directory",
            "source_credentials_file", "expected_source_principal", "expected_project_id",
            "expected_service_account_email"}
        if isinstance(sink_value, dict) and "replay_quota_refresh" in sink_value:
            sink_keys.add("replay_quota_refresh")
        sink = _keys(sink_value, sink_keys, "archive_sink")
        from .gcs_archive import valid_archive_identity, valid_archive_source, valid_bucket_name
        if (not valid_bucket_name(sink["bucket"])
                or not isinstance(sink["expected_source_principal"], str)
                or not valid_archive_source(sink["expected_source_principal"])
                or not isinstance(sink["expected_project_id"], str)
                or not isinstance(sink["expected_service_account_email"], str)
                or not valid_archive_identity(sink["expected_project_id"], sink["expected_service_account_email"])
                or type(sink["maximum_staging_bytes"]) is not int or sink["maximum_staging_bytes"] <= 0
                or type(sink["maximum_archive_bytes"]) is not int or sink["maximum_archive_bytes"] <= 0
                or type(sink["minimum_controller_free_bytes"]) is not int
                or sink["minimum_controller_free_bytes"] < 0
                or type(sink["minimum_guest_free_bytes"]) is not int or sink["minimum_guest_free_bytes"] < 0
                or type(sink["maximum_capsule_bytes"]) is not int or sink["maximum_capsule_bytes"] <= 0
                or type(sink["controller_quota_free_bytes"]) is not int or sink["controller_quota_free_bytes"] < 0):
            raise ValueError("archive_sink requires valid bucket syntax and positive measured size bounds")
        for field in ("controller_quota_evidence_path", "archive_root", "staging_directory"):
            sink[field] = _source_path(path.parent, sink[field], f"archive_sink.{field}", must_exist=False)
        sink["source_credentials_file"] = _source_path(path.parent, sink["source_credentials_file"],
            "archive_sink.source_credentials_file", must_exist=False)
        if "restore_path" in sink:
            sink["restore_path"] = _source_path(path.parent, sink["restore_path"], "archive_sink.restore_path", must_exist=False)
        from .storage_admission import validate_controller_quota_evidence
        validate_controller_quota_evidence(sink["controller_quota_free_bytes"],
            sink["controller_quota_evidence_path"], sink["controller_quota_evidence_sha256"])
        if "replay_quota_refresh" in sink:
            from .replay_quota import validate_replay_quota_scope
            quota_scope = validate_replay_quota_scope(sink["replay_quota_refresh"])
            for raw_path in quota_scope["filesystem_paths"]:
                candidate = Path(raw_path)
                if any(part.is_symlink() for part in (candidate, *candidate.parents)):
                    raise ValueError("replay quota filesystem paths cannot traverse symlinks")
            mount = Path(quota_scope["mountpoint"])
            if any(part.is_symlink() for part in (mount, *mount.parents)):
                raise ValueError("replay quota mountpoint cannot traverse symlinks")
            sink["replay_quota_refresh"] = quota_scope
    if "observer" in root:
        observer = _keys(root["observer"], {"stage_id", "campaign_id", "entry_id", "workspace",
            "state_path", "journal_path", "prepared_stage_path", "bindings_path", "launch_receipt_root"},
            "observer runtime")
        if any(not isinstance(observer[key], str) or not observer[key].strip()
               for key in ("stage_id", "campaign_id", "entry_id", "workspace")):
            raise ValueError("observer stage identity and workspace must be explicit")
        for field in ("state_path", "journal_path", "prepared_stage_path", "bindings_path", "launch_receipt_root"):
            observer[field] = _source_path(path.parent, observer[field], f"observer.{field}", must_exist=False)
        if observer["workspace"] != root["access"]["bootstrap"]["workspace"]:
            raise ValueError("observer workspace must match the source-bound guest workspace")
    from .validation_profiles import DAY_27H_PROFILE
    checkpoint = root.get("day_checkpoint")
    if checkpoint is not None:
        checkpoint = _keys(checkpoint, {"enabled", "destination_root", "cadence_seconds",
            "maximum_checkpoint_bytes", "maximum_source_bytes", "maximum_transfer_seconds",
            "maximum_io_bytes_per_second", "maximum_attempts"}, "DAY checkpoint runtime")
        if root.get("workflow_profile") != DAY_27H_PROFILE:
            raise ValueError("off-VM DAY checkpoints require diagnostic_day_27h_v1")
        if checkpoint["enabled"] is not True:
            raise ValueError("diagnostic_day_27h_v1 requires enabled off-VM checkpoints")
        if not isinstance(checkpoint["destination_root"], str):
            raise ValueError("DAY checkpoint destination must be an absolute private stage path")
        destination = Path(checkpoint["destination_root"])
        if (not destination.is_absolute() or ".." in destination.parts
                or destination.as_posix() != checkpoint["destination_root"]
                or destination.is_symlink() or not destination.is_dir()
                or any(parent.is_symlink() for parent in destination.parents)):
            raise ValueError("DAY checkpoint destination must be an existing non-symlink private path")
        observer = root.get("observer")
        if not isinstance(observer, dict) or destination != Path(observer["state_path"]).parent / "day-checkpoints":
            raise ValueError("DAY checkpoint destination must be inside the exact private per-run stage scratch")
        if (checkpoint["cadence_seconds"] != 900
                or checkpoint["maximum_checkpoint_bytes"] != 134217728
                or checkpoint["maximum_source_bytes"] != 2147483648
                or checkpoint["maximum_transfer_seconds"] != 90
                or checkpoint["maximum_attempts"] != 110
                or type(checkpoint["maximum_io_bytes_per_second"]) not in {int, float}
                or not math.isfinite(checkpoint["maximum_io_bytes_per_second"])
                or checkpoint["maximum_io_bytes_per_second"] <= 0):
            raise ValueError("DAY checkpoint profile requires the complete fixed cadence/byte/time/attempt bounds and a positive measured I/O ceiling")
        checkpoint["destination_root"] = destination
    elif root.get("workflow_profile") == DAY_27H_PROFILE:
        raise ValueError("diagnostic_day_27h_v1 requires source-bound off-VM checkpoint settings")
    if "post_measurement_barrier" in root:
        barrier = _keys(root["post_measurement_barrier"],
            {"schema_version", "barrier_id", "barrier_root", "expected_participants"},
            "post-measurement barrier")
        participants = barrier["expected_participants"]
        if (type(barrier["schema_version"]) is not int or barrier["schema_version"] != 1
                or not isinstance(barrier["barrier_id"], str) or not barrier["barrier_id"]
                or not isinstance(barrier["barrier_root"], str) or not Path(barrier["barrier_root"]).is_absolute()
                or not isinstance(participants, list) or len(participants) != 6):
            raise ValueError("post-measurement barrier must identify exactly six initialized acceptance children")
        normalized = set()
        for participant in participants:
            row = _keys(participant, {"entry_id", "provider", "run_id"}, "barrier participant")
            if (row["entry_id"] not in {"V-S1", "V-S3"} or row["provider"] not in {"aws", "azure", "gcp"}
                    or not isinstance(row["run_id"], str) or not row["run_id"]):
                raise ValueError("post-measurement barrier participant is outside the registered normal acceptance pair")
            identity = (row["entry_id"], row["provider"], row["run_id"])
            if identity in normalized:
                raise ValueError("post-measurement barrier participants must be unique")
            normalized.add(identity)
        if ({(entry, provider) for entry, provider, _ in normalized}
                != {(entry, provider) for entry in ("V-S1", "V-S3") for provider in ("aws", "azure", "gcp")}):
            raise ValueError("post-measurement barrier must cover every provider child of both registered entries")
    if "azure_auxiliary_cleanup" in root:
        auxiliary = _keys(root["azure_auxiliary_cleanup"], {"schema_version", "cohort_id", "state_root",
            "subscription_id", "region", "resource_group_id", "watcher_id", "profile", "owners",
            "card_path", "cohort_manifest_path"},
            "Azure auxiliary cleanup")
        if (type(auxiliary["schema_version"]) is not int or auxiliary["schema_version"] != 1
                or not isinstance(auxiliary["cohort_id"], str) or not auxiliary["cohort_id"]
                or not isinstance(auxiliary["state_root"], str) or not Path(auxiliary["state_root"]).is_absolute()
                or auxiliary["profile"] not in {"normal_pair", "calibration_self", "diagnostic_day_27h"}
                or not isinstance(auxiliary["card_path"], str)
                or not isinstance(auxiliary["cohort_manifest_path"], str)):
            raise ValueError("Azure auxiliary cleanup runtime binding is malformed")
        auxiliary["state_root"] = str(_source_path(path.parent, auxiliary["state_root"],
            "azure_auxiliary_cleanup.state_root", must_exist=False))
        auxiliary["card_path"] = _source_path(path.parent, auxiliary["card_path"],
            "azure_auxiliary_cleanup.card_path", must_exist=not allow_missing_approval_evidence)
        auxiliary["cohort_manifest_path"] = _source_path(path.parent, auxiliary["cohort_manifest_path"],
            "azure_auxiliary_cleanup.cohort_manifest_path")
    if "measurement_start_barrier" in root:
        raw_barrier = root["measurement_start_barrier"]
        ready_policy = isinstance(raw_barrier, dict) and raw_barrier.get("start_policy") == "all_ready"
        independent_policy = (isinstance(raw_barrier, dict)
            and raw_barrier.get("start_policy") == "independent_ready")
        barrier_keys = {"schema_version", "barrier_id", "barrier_root", "expected_participants",
            "start_policy", "execution_window", "ready_window_seconds"} if ready_policy else {
            "schema_version", "barrier_id", "barrier_root", "expected_participants", "start_utc"}
        if independent_policy and isinstance(raw_barrier, dict):
            barrier_keys = {"schema_version", "barrier_id", "barrier_root", "expected_participants",
                "start_policy", "execution_window", "dispatch_window_utc"}
        if ready_policy and isinstance(raw_barrier, dict) and "dispatch_window_utc" in raw_barrier:
            barrier_keys.add("dispatch_window_utc")
        barrier = _keys(raw_barrier, barrier_keys, "measurement start barrier")
        participants = barrier["expected_participants"]
        calibration_entry = (root.get("workflow_profile") == "all_cloud_calibration_v1"
            or (isinstance(root.get("observer"), dict)
                and root["observer"].get("entry_id") == "CAL-S1"))
        day_entry = (root.get("workflow_profile") in {"diagnostic_day_26h_v1", "diagnostic_day_27h_v1"}
            or (isinstance(root.get("observer"), dict)
                and root["observer"].get("entry_id") == "DAY"))
        expected_count = 3 if calibration_entry or day_entry else 6
        if independent_policy and not (
                calibration_entry and root.get("workflow_profile") == "all_cloud_calibration_v1"
                and isinstance(root.get("calibration_plan_authority_source"), dict)
                and root.get("calibration_manual_review_fallback") is False
                or day_entry and root.get("workflow_profile") in {"diagnostic_day_26h_v1", "diagnostic_day_27h_v1"}
                and isinstance(root.get("day_plan_authority_source"), dict)
                and root.get("day_manual_review_fallback") is False):
            raise ValueError("independent-ready start requires source-bound CAL or DAY plan authority")
        start = None
        if not ready_policy and not independent_policy:
            try:
                start = datetime.fromisoformat(str(barrier["start_utc"]).replace("Z", "+00:00"))
            except ValueError as exc:
                raise ValueError("measurement start barrier needs its fixed reviewed UTC start") from exc
        if (type(barrier["schema_version"]) is not int or barrier["schema_version"] != 1
                or not isinstance(barrier["barrier_id"], str) or not barrier["barrier_id"]
                or not isinstance(barrier["barrier_root"], str) or not Path(barrier["barrier_root"]).is_absolute()
                or (not ready_policy and not independent_policy and (start.tzinfo is None or start.utcoffset() is None or start.utcoffset().total_seconds() != 0))
                or not isinstance(participants, list) or len(participants) != expected_count):
            raise ValueError("measurement start barrier participant set or timing policy is invalid")
        if ready_policy and (root.get("workflow_profile") not in {"all_cloud_acceptance_v1", "all_cloud_calibration_v1"}
                or barrier["ready_window_seconds"] != 600 or barrier["start_policy"] != "all_ready"):
            raise ValueError("ready-triggered measurement barriers require the fixed validation profile window")
        if independent_policy and root.get("workflow_profile") not in {
                "all_cloud_calibration_v1", "diagnostic_day_26h_v1", "diagnostic_day_27h_v1"}:
            raise ValueError("independent-ready measurement start is limited to source-bound CAL or DAY")
        if ready_policy or independent_policy:
            window = _keys(barrier["execution_window"], {"not_before_utc", "not_after_utc"},
                "measurement start execution window")
            try:
                window_start = datetime.fromisoformat(window["not_before_utc"].replace("Z", "+00:00"))
                window_end = datetime.fromisoformat(window["not_after_utc"].replace("Z", "+00:00"))
            except (AttributeError, ValueError) as exc:
                raise ValueError("ready-triggered barrier execution window must use UTC timestamps") from exc
            if (window_start.tzinfo is None or window_start.utcoffset() is None
                    or window_end.tzinfo is None or window_end.utcoffset() is None
                    or window_start.utcoffset().total_seconds() != 0
                    or window_end.utcoffset().total_seconds() != 0
                    or window_end <= window_start):
                raise ValueError("ready-triggered barrier execution window is invalid")
            if independent_policy and "dispatch_window_utc" not in barrier:
                raise ValueError("independent-ready start must bind its dispatch window")
            has_runtime_dispatch = "dispatch_window_utc" in root
            has_barrier_dispatch = "dispatch_window_utc" in barrier
            if has_runtime_dispatch != has_barrier_dispatch:
                raise ValueError("ready-triggered dispatch window must be bound in both runtime and barrier")
            if has_runtime_dispatch:
                dispatch = _keys(root["dispatch_window_utc"], {"not_before_utc", "not_after_utc"},
                    "runtime dispatch window")
                barrier_dispatch = _keys(barrier["dispatch_window_utc"], {"not_before_utc", "not_after_utc"},
                    "measurement start dispatch window")
                try:
                    dispatch_bounds = [datetime.fromisoformat(dispatch[name].replace("Z", "+00:00"))
                        for name in ("not_before_utc", "not_after_utc")]
                    barrier_bounds = [datetime.fromisoformat(barrier_dispatch[name].replace("Z", "+00:00"))
                        for name in ("not_before_utc", "not_after_utc")]
                except (AttributeError, ValueError) as exc:
                    raise ValueError("ready-triggered dispatch window bounds must use UTC timestamps") from exc
                if (any(value.tzinfo is None or value.utcoffset() is None or value.utcoffset().total_seconds() != 0
                            for value in dispatch_bounds + barrier_bounds)
                        or dispatch_bounds[1] <= dispatch_bounds[0]
                        or dispatch_bounds[1] > window_end
                        or dispatch_bounds != barrier_bounds):
                    raise ValueError("ready-triggered dispatch window is malformed or mismatched")
                root["dispatch_window_utc"] = {name: value.astimezone(timezone.utc).isoformat()
                    for name, value in zip(("not_before_utc", "not_after_utc"), dispatch_bounds)}
                barrier["dispatch_window_utc"] = dict(root["dispatch_window_utc"])
        elif "dispatch_window_utc" in root or "dispatch_window_utc" in barrier:
            raise ValueError("dispatch_window_utc is allowed only for ready-triggered validation profiles")
        expected_entries = ({"DAY"} if day_entry else
            {"CAL-S1"} if calibration_entry else {"V-S1", "V-S3"})
        expected_pairs = {(entry, provider) for entry in expected_entries for provider in {"aws", "azure", "gcp"}}
        identities = set()
        pairs = set()
        for participant in participants:
            row = _keys(participant, {"entry_id", "provider", "run_id"}, "measurement start participant")
            if (row["entry_id"] not in expected_entries or row["provider"] not in {"aws", "azure", "gcp"}
                    or not isinstance(row["run_id"], str) or not row["run_id"]):
                raise ValueError("measurement start participant is outside the registered normal acceptance pair")
            identity = (row["entry_id"], row["provider"], row["run_id"])
            if identity in identities:
                raise ValueError("measurement start barrier participants must be unique")
            identities.add(identity)
            pairs.add(identity[:2])
        if pairs != expected_pairs:
            raise ValueError("measurement start barrier must cover the exact registered validation participants")
    allowance = _keys(root["allowance"], {"registration_seconds", "provision_seconds",
        "readiness_seconds", "stabilization_seconds", "measurement_seconds",
        "measurement_shutdown_seconds", "retrieval_seconds", "cleanup_seconds",
        "source_id", "provider_leads_seconds", "completed_stages"}, "allowance")
    access = _keys(root["access"], {"timeouts", "readiness", "bootstrap", "guest_remote_root",
        "diagnostic_interfaces"}, "access")
    if root.get("workflow_profile"):
        access["readiness"] = {**access["readiness"], "attempt_ceiling": 300}
    remote_root = access["guest_remote_root"]
    if (not isinstance(remote_root, str) or not remote_root.startswith("/")
            or Path(remote_root).as_posix() != remote_root
            or any(part in {".", ".."} for part in Path(remote_root).parts)):
        raise ValueError("guest_remote_root must be a normalized absolute path")
    providers = root["providers"]
    if not isinstance(providers, dict) or not providers or set(providers) - {"aws", "azure", "gcp"}:
        raise ValueError("providers must select one or more supported providers")
    if selected_providers is not None and set(providers) != selected_providers:
        raise ValueError("runtime providers must exactly match the selected campaign providers")
    interfaces = access["diagnostic_interfaces"]
    if not isinstance(interfaces, dict) or set(interfaces) != set(providers):
        raise ValueError("diagnostic interfaces must exactly match selected providers")
    for provider, roles in interfaces.items():
        if not isinstance(roles, dict) or set(roles) != {"vm_a", "vm_b"} or any(
                not isinstance(name, str) or not name.strip() for name in roles.values()):
            raise ValueError(f"diagnostic interfaces for {provider} must name vm_a and vm_b")
    if not isinstance(allowance["provider_leads_seconds"], dict) or set(allowance["provider_leads_seconds"]) != set(providers):
        raise ValueError("allowance provider leads must exactly match selected providers")
    if allowance["completed_stages"] != []:
        raise ValueError("initial allowance completed_stages must be empty")
    try:
        from .admission import WorkflowAllowance
        root["allowance"] = WorkflowAllowance(**allowance)
    except (TypeError, ValueError) as exc:
        raise ValueError("allowance does not match the strict F11 workflow contract") from exc
    workflow_profile = root.get("workflow_profile")
    auxiliary = root.get("azure_auxiliary_cleanup")
    if auxiliary is not None:
        if "azure" not in providers or workflow_profile not in {
                "all_cloud_acceptance_v1", "all_cloud_calibration_v1", "diagnostic_day_27h_v1"}:
            raise ValueError("Azure auxiliary cleanup is restricted to the registered normal, calibration, or checkpointed DAY profile")
        expected_aux_profile = ("normal_pair" if workflow_profile == "all_cloud_acceptance_v1" else
            "calibration_self" if workflow_profile == "all_cloud_calibration_v1" else
            "diagnostic_day_27h")
        if auxiliary["profile"] != expected_aux_profile:
            raise ValueError("Azure auxiliary cleanup scope differs from the selected workflow profile")
        if (expected_aux_profile == "normal_pair" and "post_measurement_barrier" not in root
                or expected_aux_profile in {"calibration_self", "diagnostic_day_27h"}
                    and "measurement_start_barrier" not in root):
            raise ValueError("Azure auxiliary cleanup requires the exact source-bound cohort barrier")
    from .validation_profiles import PROFILE_SPECS, validate_profile_allowance
    if workflow_profile is not None:
        if workflow_profile not in PROFILE_SPECS:
            raise ValueError("runtime workflow_profile is unsupported")
        validate_profile_allowance(workflow_profile, root["allowance"], set(providers))
        registration_timeout = root.get("provider_registration_timeout_seconds")
        if type(registration_timeout) is not int or registration_timeout != PROFILE_SPECS[workflow_profile]["provider_registration_seconds"]:
            raise ValueError("runtime per-provider registration timeout does not match the fixed profile")
        review_path = root.get("plan_review_admission_path")
        if not isinstance(review_path, str) or not Path(review_path).is_absolute():
            raise ValueError("profiled runtime requires an absolute shared plan-review admission path")
        root["plan_review_admission_path"] = _source_path(path.parent, review_path,
            "plan_review_admission_path", must_exist=False)
    elif any(key in root for key in ("provider_registration_timeout_seconds", "plan_review_admission_path")):
        raise ValueError("profile runtime bindings require workflow_profile")
    from .access import TimeoutPolicy
    from .bootstrap import BootstrapConfig
    from .readiness import ReadinessConfig
    access["timeouts"] = TimeoutPolicy.model_validate(access["timeouts"])
    access["readiness"] = ReadinessConfig.model_validate(access["readiness"])
    access["bootstrap"] = BootstrapConfig.model_validate(access["bootstrap"])
    option_keys = {
        "aws": {"account_id", "controller_cidr", "ami_ids", "public_key_path", "authentication_reference"},
        "gcp": {"project_id", "controller_cidr", "images", "public_key_path", "authentication_reference"},
        "azure": {"subscription_id", "tenant_id", "controller_cidr", "selected_image",
            "ssh_public_key_path", "authentication_reference", "poll_seconds", "command_timeout_seconds"},
    }
    refs = {"aws": {"expiry_cost_path", "primary_review_path"},
        "gcp": {"workflow_cost_handoff_path", "support_cost_path", "primary_review_path"},
        "azure": {"expiry_cost_path", "primary_review_path"}}
    for provider, value in providers.items():
        row = _keys(value, {"options", "bootstrap_template", "terraform_directory", "sources"}, f"providers.{provider}")
        optional = {"plan_review_timeout_seconds"}
        if provider == "aws":
            optional.add("iam_settle_seconds")
            optional.add("expiry_role_permissions_boundary_arn")
        present = optional & set(row["options"]) if isinstance(row["options"], dict) else set()
        options = _keys(row["options"], option_keys[provider] | present, f"providers.{provider}.options")
        if "plan_review_timeout_seconds" in present:
            _plan_review_timeout_seconds(options, workflow_profile)
        if "iam_settle_seconds" in present:
            seconds = options["iam_settle_seconds"]
            if type(seconds) is not int or not 0 <= seconds <= 60:
                raise ValueError("iam_settle_seconds must be an integer in 0..60")
        for name in ("public_key_path", "ssh_public_key_path"):
            if name in options:
                options[name] = _source_path(path.parent, options[name], f"providers.{provider}.{name}")
        row["bootstrap_template"] = _source_path(path.parent, row["bootstrap_template"], f"providers.{provider}.bootstrap_template")
        tf_dir = Path(row["terraform_directory"])
        if not tf_dir.is_absolute():
            tf_dir = path.parent / tf_dir
        if tf_dir.is_symlink() or not tf_dir.is_dir() or any(parent.is_symlink() for parent in tf_dir.parents):
            raise ValueError(f"providers.{provider}.terraform_directory must be a source directory")
        row["terraform_directory"] = tf_dir
        sources = _keys(row["sources"], refs[provider], f"providers.{provider}.sources")
        for name, source in list(sources.items()):
            if source is not None:
                sources[name] = _source_path(path.parent, source, f"providers.{provider}.sources.{name}")
    if not isinstance(root["approval_refs"], dict):
        raise ValueError("approval_refs must be a map of existing F11 gate names to evidence files")
    allowed_gates = {"f10_offline", "paid_authorization", "quota_review", "paid_acceptance", "common_n",
        "study_window", "calibration_authorized", "diagnostic_day_authorized", "size_export_review",
        "optional_review", "original_failure", "weekly_concurrency", "paired_acceptance", "azure_shared_cleanup"}
    if set(root["approval_refs"]) - allowed_gates:
        raise ValueError("approval_refs names an unknown F11 gate")
    root["approval_refs"] = {key: _source_path(path.parent, value, f"approval_refs.{key}",
                                must_exist=not allow_missing_approval_evidence)
                              for key, value in root["approval_refs"].items()}
    if "azure_auxiliary_cleanup" in root and (
            root["approval_refs"].get("azure_shared_cleanup") != root["azure_auxiliary_cleanup"]["card_path"]):
        raise ValueError("Azure auxiliary cleanup requires its exact source-bound approval_refs card")
    root["approval_evidence"] = {}
    for key, reference in root["approval_refs"].items():
        if (allow_missing_approval_evidence and not reference.exists()
                and not reference.is_symlink()):
            continue
        try:
            evidence = json.loads(reference.read_text(encoding="utf-8"), object_pairs_hook=_object,
                                  parse_constant=_constant)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"approval evidence {key} is not valid source JSON") from exc
        if not isinstance(evidence, dict):
            raise ValueError(f"approval evidence {key} must be a JSON object")
        declared_path = evidence.get("source_path")
        declared_hash = evidence.get("source_sha256")
        if not isinstance(declared_path, str) or not isinstance(declared_hash, str):
            raise ValueError(f"approval evidence {key} must identify source_path and source_sha256")
        source = _source_path(reference.parent, declared_path, f"approval_evidence.{key}.source_path")
        if hashlib.sha256(source.read_bytes()).hexdigest() != declared_hash:
            raise ValueError(f"approval evidence {key} source hash does not match its bytes")
        root["approval_evidence"][key] = {**evidence, "source_path": str(source)}
    root["runtime_source"] = {"path": str(path),
        "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
    if "azure_auxiliary_cleanup" in root:
        auxiliary = root["azure_auxiliary_cleanup"]
        card = root["approval_evidence"].get("azure_shared_cleanup")
        auxiliary["owners"] = _validate_azure_auxiliary_owners(auxiliary, root)
        manifest = json.loads(auxiliary["cohort_manifest_path"].read_text(encoding="utf-8"))
        if (manifest.get("cohort_id") != auxiliary["cohort_id"]
                or manifest.get("owners") != auxiliary["owners"]):
            raise ValueError("Azure auxiliary cleanup cohort manifest differs from the frozen runtime scope")
        member = next((item for item in manifest.get("members", [])
            if item.get("runtime_path") == str(path)), None)
        if (member is None or member.get("runtime_sha256") != root["runtime_source"]["sha256"]
                or member.get("entry_id") not in {owner["entry_id"] for owner in auxiliary["owners"]}):
            raise ValueError("Azure auxiliary cleanup cohort manifest does not bind this exact runtime source")
        _validate_azure_parent_snapshot(member, root, path, auxiliary)
        if card is None or card.get("approval_status") != "approved":
            if not allow_missing_approval_evidence:
                if card is None:
                    raise ValueError("Azure auxiliary cleanup approval card is unavailable")
                raise PermissionError("Azure auxiliary cleanup approval card is not explicitly approved")
            # Draft preflight has no destructive authority. Leave the frozen
            # scope visible for source hashing, but omit the coordinator binding.
            auxiliary.pop("authorization", None)
        else:
            auxiliary["authorization"] = {"card_path": str(auxiliary["card_path"]),
                "card_sha256": hashlib.sha256(auxiliary["card_path"].read_bytes()).hexdigest(),
                "cohort_manifest_path": str(auxiliary["cohort_manifest_path"]),
                "cohort_manifest_sha256": hashlib.sha256(auxiliary["cohort_manifest_path"].read_bytes()).hexdigest()}
            auxiliary.pop("card_path")
            auxiliary.pop("cohort_manifest_path")
            from .azure_auxiliary_cleanup import validate_spec
            validate_spec(auxiliary)
    return root


def _validate_azure_auxiliary_owners(auxiliary: dict[str, Any], runtime: dict[str, Any]) -> list[dict[str, str]]:
    owners = auxiliary.get("owners")
    expected_count = 2 if auxiliary["profile"] == "normal_pair" else 1
    if not isinstance(owners, list) or len(owners) != expected_count:
        raise ValueError("Azure auxiliary cleanup must identify exactly its registered Azure parent set")
    normalized = []
    required = {"entry_id", "run_id", "campaign_id", "deployment_id", "config_sha256",
        "resource_group_id", "vm_ids", "nic_ids"}
    for row in owners:
        owner = _keys(row, required, "Azure auxiliary cleanup owner")
        if (not all(isinstance(owner[k], str) and owner[k]
                for k in required - {"vm_ids", "nic_ids"})
                or not re.fullmatch(r"[a-f0-9]{64}", owner["config_sha256"])
                or not isinstance(owner["vm_ids"], list) or not isinstance(owner["nic_ids"], list)):
            raise ValueError("Azure auxiliary cleanup owner identity is invalid")
        normalized.append({key: owner[key] for key in ("entry_id", "run_id", "campaign_id", "deployment_id", "config_sha256",
            "resource_group_id", "vm_ids", "nic_ids")})
    from .azure_auxiliary_cleanup import owner_key
    for owner in normalized:
        owner_key(owner)
    if len({(row["entry_id"], row["run_id"], row["deployment_id"]) for row in normalized}) != expected_count:
        raise ValueError("Azure auxiliary cleanup owners must be unique")
    expected_entries = ({"V-S1", "V-S3"} if auxiliary["profile"] == "normal_pair" else
        {"CAL-S1"} if auxiliary["profile"] == "calibration_self" else {"DAY"})
    if {row["entry_id"] for row in normalized} != expected_entries:
        raise ValueError("Azure auxiliary cleanup owners are outside normal pair, calibration, or exact DAY scope")
    participants = (runtime.get("post_measurement_barrier", {}).get("expected_participants", [])
        if auxiliary["profile"] == "normal_pair" else runtime.get("measurement_start_barrier", {}).get("expected_participants", []))
    expected_runs = {(row.get("entry_id"), row.get("run_id")) for row in participants
        if row.get("provider") == "azure"}
    if {(row["entry_id"], row["run_id"]) for row in normalized} != expected_runs:
        raise ValueError("Azure auxiliary cleanup owners differ from the source-bound runtime barrier identities")
    return normalized


def _validate_azure_parent_snapshot(member: dict[str, Any], runtime: dict[str, Any],
                                    runtime_path: Path, auxiliary: dict[str, Any]) -> None:
    """Bind the cohort's immutable initialized-parent bytes to the live parent identity."""
    from .manifests import CampaignManifest, ChildRunManifest

    snapshot_value = member.get("parent_manifest_path")
    expected_hash = member.get("parent_manifest_sha256")
    live_value = runtime.get("initialized_campaign_manifest")
    if (not isinstance(snapshot_value, str) or not isinstance(expected_hash, str)
            or not isinstance(live_value, (str, Path))):
        raise ValueError("Azure auxiliary cleanup requires initialized parent snapshot and live identity paths")
    snapshot = Path(snapshot_value)
    live = Path(live_value)
    if not snapshot.is_absolute():
        snapshot = runtime_path.parent / snapshot
    if not live.is_absolute():
        live = runtime_path.parent / live
    snapshot = snapshot.absolute()
    live = live.absolute()
    if (any(part.is_symlink() for path in (snapshot, live) for part in (path, *path.parents))
            or snapshot == live
            or not snapshot.is_file() or not live.is_file()
            or snapshot.parent != runtime_path.parent.resolve()):
        raise ValueError("Azure auxiliary cleanup initialized parent snapshot is outside its private stage or aliases the live manifest")
    snapshot_bytes = snapshot.read_bytes()
    if hashlib.sha256(snapshot_bytes).hexdigest() != expected_hash:
        raise ValueError("Azure auxiliary cleanup initialized parent snapshot hash mismatch")
    snapshot_parent = CampaignManifest.model_validate_json(snapshot_bytes)
    live_parent = CampaignManifest.model_validate_json(live.read_bytes())
    mutable = {"reservation", "aggregate_state", "updated_at", "lifecycle_events"}
    if (snapshot_parent.model_dump(mode="json", exclude=mutable)
            != live_parent.model_dump(mode="json", exclude=mutable)):
        raise ValueError("Azure auxiliary cleanup initialized parent snapshot differs from live parent identity")
    owner = next((item for item in auxiliary["owners"] if item["entry_id"] == member.get("entry_id")), None)
    azure_reference = next((item for item in snapshot_parent.child_runs if str(item.provider) == "azure"), None)
    if owner is None or azure_reference is None or azure_reference.run_id != owner["run_id"]:
        raise ValueError("Azure auxiliary cleanup snapshot does not identify its source-bound Azure child")
    repository_root = Path(__file__).resolve().parents[2]
    child_path = Path(azure_reference.manifest_path)
    if not child_path.is_absolute():
        child_path = repository_root / child_path
    child_path = child_path.absolute()
    if (any(part.is_symlink() for part in (child_path, *child_path.parents))
            or not child_path.is_file()):
        raise ValueError("Azure auxiliary cleanup initialized child manifest is unavailable")
    child = ChildRunManifest.model_validate_json(child_path.read_bytes())
    if (child.provider != "azure" or child.run_id != owner["run_id"]
            or child.campaign_id != owner["campaign_id"] or child.deployment_id != owner["deployment_id"]
            or child.config_provenance.sha256 != owner["config_sha256"]):
        raise ValueError("Azure auxiliary cleanup owner differs from initialized parent and child identities")


def _azure_auxiliary_for_child(runtime: dict[str, Any], child: Any, deployment: Any) -> dict[str, Any] | None:
    auxiliary = runtime.get("azure_auxiliary_cleanup")
    if auxiliary is None or "authorization" not in auxiliary:
        return None
    matches = [owner for owner in auxiliary["owners"] if owner["run_id"] == child.run_id
        and owner["deployment_id"] == child.deployment_id and owner["config_sha256"] == deployment.config_sha256]
    if len(matches) != 1:
        raise ValueError("Azure auxiliary cleanup card does not bind this exact initialized deployment")
    return auxiliary


def load_initialized_campaign(parent_path: Path, *, repository_root: Path,
                              config_path: Path, schedule_path: Path | None = None):
    """Read existing CLI-init identities without allocating or rewriting them."""
    from .manifests import CampaignManifest, ChildRunManifest

    parent_path = Path(parent_path)
    repository_root = Path(repository_root).resolve(strict=True)
    if parent_path.is_symlink() or not parent_path.is_file():
        raise ValueError("initialized campaign manifest must be a regular source file")
    parent = CampaignManifest.model_validate_json(parent_path.read_text(encoding="utf-8"))
    children = {}
    for reference in parent.child_runs:
        manifest_path = (repository_root / reference.manifest_path).resolve(strict=True)
        if manifest_path.is_symlink() or not manifest_path.is_file():
            raise ValueError("initialized child manifest is unavailable")
        child = ChildRunManifest.model_validate_json(manifest_path.read_text(encoding="utf-8"))
        if (child.campaign_id != parent.campaign_id or child.provider != reference.provider
                or child.run_id != reference.run_id or child.execution_state != "initialized"
                or child.actual_started_at is not None or child.actual_finished_at is not None
                or child.commands or child.timings or child.artifact_records):
            raise ValueError("initialized child identity has already launched or differs from parent")
        children[str(child.provider)] = child
    selected = {str(provider) for provider in parent.selected_providers}
    if set(children) != selected:
        raise ValueError("initialized parent does not contain exactly the selected provider children")

    def verified_snapshot(relative: str, expected_hash: str, label: str) -> Path:
        target = (repository_root / relative).resolve(strict=True)
        if target.is_symlink() or not target.is_file():
            raise ValueError(f"initialized {label} snapshot is unavailable")
        if hashlib.sha256(target.read_bytes()).hexdigest() != expected_hash:
            raise ValueError(f"initialized {label} snapshot hash does not match its manifest")
        return target

    source = Path(config_path).resolve(strict=True)
    source_hash = hashlib.sha256(source.read_bytes()).hexdigest()
    if source_hash != parent.config_provenance.sha256:
        raise ValueError("CLI config bytes differ from the initialized source identity")
    for child in children.values():
        verified_snapshot(child.config_provenance.snapshot_path, child.config_provenance.sha256, "config")
        if child.config_provenance.resolved_snapshot_sha256.value is None:
            raise ValueError("initialized resolved config snapshot hash is unavailable")
        verified_snapshot(child.config_provenance.resolved_snapshot_path,
            child.config_provenance.resolved_snapshot_sha256.value, "resolved config")
        if schedule_path is not None:
            if child.config_provenance.schedule_sha256.value is None:
                raise ValueError("initialized schedule snapshot identity is unavailable")
            snapshot = str(Path(child.config_provenance.snapshot_path).parent / "schedule.csv")
            verified_snapshot(snapshot,
                child.config_provenance.schedule_sha256.value, "schedule")
    return parent, children


def build_admission_request(*, campaign: Any, parent: Any, children: dict[str, Any],
                            costs: Any, runtime: dict[str, Any],
                            ledger_state: dict[str, Any] | None = None,
                            controller_session_id: str | None = None):
    """Build F11 inputs from the initialized identities and exact sourced cost rows."""
    from decimal import Decimal
    from .admission import (AdmissionPlan, WorkflowAllowance, rounded_provider_cost_total,
        validate_timing_profile_allowance)
    from .contracts.admission import ReservationRequest
    from .contracts.common import Evidence, Provider
    from .contracts.deployment import ProviderDeploymentInput
    from .validation_profiles import DAY_26H_PROFILE

    providers = {Provider(item.provider).value: item for item in campaign.observations}
    child_ids = {provider: child.run_id for provider, child in children.items()}
    if set(providers) != set(child_ids) or set(runtime["providers"]) != set(child_ids):
        raise ValueError("runtime, initialized manifests and resolved provider set must match")
    if any(child.execution_state != "initialized" for child in children.values()):
        raise ValueError("initialized child already contains lifecycle execution")
    rows = costs.payload.get("provider_run_envelopes")
    templates = costs.payload.get("provider_run_envelope_templates", {})
    if templates:
        source_rows = templates.get(campaign.config_id)
        if not isinstance(source_rows, dict) or any("run_id" in row for row in source_rows.values() if isinstance(row, dict)):
            raise ValueError("refreshed cost source requires identity-free templates for this config")
        rows = {provider: {**row, "run_id": child_ids[provider]}
                for provider, row in source_rows.items() if provider in child_ids and isinstance(row, dict)}
    if not isinstance(rows, dict) or set(rows) != set(child_ids):
        raise ValueError("refreshed cost input must contain exact per-provider run envelopes")
    envelopes = {}
    funding: dict[str, Decimal] = {}
    for provider, row in rows.items():
        if not isinstance(row, dict) or row.get("run_id") != child_ids[provider]:
            raise ValueError("cost envelope run identity differs from initialized child")
        envelopes[provider] = {**row, "source_path": costs.source_path,
                               "source_sha256": costs.payload_sha256}
        components = row.get("components")
        if not isinstance(components, dict):
            raise ValueError("cost envelope components are unavailable")
        for component in components.values():
            if not isinstance(component, dict) or not isinstance(component.get("funding_bucket"), str):
                raise ValueError("cost envelope funding source is invalid")
            bucket = component["funding_bucket"]
            try:
                amount = Decimal(str(component["amount_usd"]))
            except Exception as exc:
                raise ValueError("cost envelope amount is invalid") from exc
            funding[bucket] = funding.get(bucket, Decimal("0")) + amount
    # Admission reserves each complete provider liability independently. Keep
    # request construction on the same four-decimal USD ceiling basis so a
    # multi-provider request cannot understate the sum of those reservations.
    estimated = rounded_provider_cost_total(rows)
    allowance = runtime["allowance"]
    validate_timing_profile_allowance(campaign.admission.timing_profile, allowance, set(child_ids))
    from .admission import validate_workflow_profile_allowance
    validate_workflow_profile_allowance(campaign.admission.workflow_profile, allowance, set(child_ids))
    if set(allowance.provider_leads_seconds) != set(child_ids):
        raise ValueError("allowance provider set differs from initialized campaign")
    schedule = campaign.schedule_entry.value
    outstanding_cleanup = False
    if ledger_state is not None:
        reservations = ledger_state.get("reservations")
        cleanup_blocked = ledger_state.get("cleanup_blocked")
        if not isinstance(reservations, dict) or not isinstance(cleanup_blocked, list):
            raise ValueError("ledger cleanup state is malformed")
        outstanding_cleanup = bool(cleanup_blocked) or any(
            isinstance(record, dict) and record.get("cleanup_open")
            and record.get("session") != controller_session_id
            for record in reservations.values())
    profile_source_bound = (campaign.admission.timing_profile is not None
        or campaign.admission.workflow_profile in {DAY_26H_PROFILE, "diagnostic_day_27h_v1"})
    request = ReservationRequest(schema_version=2, campaign_id=parent.campaign_id,
        config_id=campaign.config_id,
        schedule_entry_id=(Evidence[str](value=schedule.entry_id) if schedule else
            Evidence[str](unavailable_reason="acceptance has no schedule row")),
        selected_providers=[Provider(name) for name in child_ids], mode=campaign.mode,
        priority=campaign.admission.priority, lifetime_cap_seconds=campaign.admission.lifetime_cap_seconds,
        week_workflow_lifetime_cap_seconds=campaign.admission.week_workflow_lifetime_cap_seconds,
        timing_profile=campaign.admission.timing_profile,
        workflow_profile=campaign.admission.workflow_profile,
        experiment_id=campaign.experiment_id if profile_source_bound else None,
        context=campaign.context if profile_source_bound else None,
        scenario=campaign.scenario if profile_source_bound else None,
        config_sha256=campaign.config_source.sha256 if profile_source_bound else None,
        resolved_sha256=campaign.resolved_sha256 if profile_source_bound else None,
        estimated_cost_usd=Evidence[float](value=float(estimated)), source_path=costs.source_path,
        source_sha256=costs.payload_sha256,
        incurred_cost_usd=Evidence[float](unavailable_reason="F11 ledger derives current incurred charges"),
        active_reserved_usd=Evidence[float](unavailable_reason="F11 ledger derives active reservations"),
        outstanding_cleanup=outstanding_cleanup)
    namespaces = {}
    for provider, child in children.items():
        if provider == "aws":
            from .providers.aws import _namespace
            namespaces[provider] = _namespace(child)
        elif provider == "gcp":
            namespaces[provider] = child.run_id
        else:
            from .azure_provider import _slug
            observation = providers[provider]
            deployment = ProviderDeploymentInput.from_observation(
                    observation, campaign_id=parent.campaign_id, run_id=child.run_id,
                    observation_id=child.observation_id, deployment_id=child.deployment_id,
                    bootstrap_template=str(runtime["providers"][provider]["bootstrap_template"]),
                    terraform_directory=str(runtime["providers"][provider]["terraform_directory"]),
                    child_result_path=str(next(ref.result_path for ref in parent.child_runs
                        if str(ref.provider) == provider)),
                    config_sha256=child.config_provenance.sha256,
                    resolved_sha256=child.config_provenance.resolved_snapshot_sha256,
                    implementation_git_commit=child.config_provenance.implementation_git_commit,
                    design_git_commit=child.config_provenance.design_git_commit)
            namespaces[provider] = _slug(deployment)
    prerequisites = runtime.get("approval_evidence", {})
    # Keep the validated cost payload immutable while deriving runtime support
    # evidence. Mutating this nested mapping makes its in-memory value diverge
    # from the source bytes F11 re-reads before reserve.
    support = dict(costs.payload.get("provider_support", {}))
    if "aws" in child_ids:
        from .admission import aws_expiry_cost_handoff
        aws_source = runtime["providers"]["aws"]["sources"]["expiry_cost_path"]
        if aws_source is None:
            raise ValueError("AWS expiry cost source is required for provider protection")
        observation = providers["aws"]
        regions = sorted({observation.vm_a.region, observation.vm_b.region})
        support = {**support, "aws": aws_expiry_cost_handoff(
            costs, aws_source, regions, reservation_sha256=costs.payload_sha256, config_id=campaign.config_id)}
    for provider in child_ids:
        if provider == "aws":
            continue
        envelope = envelopes[provider]
        included = envelope["components"]["expiry_cleanup_support"]["amount_usd"]
        support[provider] = {"source_path": costs.source_path,
            "source_sha256": costs.payload_sha256, "included_usd": included}
    plan = AdmissionPlan(campaign, child_ids, namespaces, costs, allowance,
        execution_scope="paid_request", prerequisites=prerequisites,
        funding=funding, provider_support=support,
        original_failure=prerequisites.get("original_failure"),
        optional_reviewed="optional_review" in prerequisites,
        optional_review_evidence=({"priority": prerequisites["optional_review"]}
            if "optional_review" in prerequisites else {}),
        observation_id=next(iter(children.values())).observation_id,
        cost_envelopes=envelopes,
        financial_binding=_financial_runtime_binding(runtime, children))
    return request, plan


def _effective_financial_runtime(runtime: dict[str, Any]) -> dict[str, Any]:
    """Remove independently source-bound metadata injected after frozen runtime load."""
    return {k: v for k, v in runtime.items()
        if k not in {"approval_evidence", "runtime_source", "sleep", "acceptance_plan_authority",
            "calibration_plan_authority", "day_plan_authority", "week_plan_authority",
            "week_source_transition"}}


def _financial_runtime_binding(runtime, children):
    """Bind actual executable/template bytes, effective settings and initialized revision.

    Does not read credentials or emit their contents. Only source digests are retained.
    """
    from .financial_controls import digest
    from .manifests import RepositoryGitProvenance
    root = Path(__file__).resolve().parents[2]
    sources = dict()
    def add(path):
        path = Path(path).absolute()
        if path.is_file() and not path.is_symlink():
            sources[str(path)] = hashlib.sha256(path.read_bytes()).hexdigest()
    for path in (root / "src/cloud_network_benchmark").rglob("*.py"):
        add(path)
    for row in runtime["providers"].values():
        add(row["bootstrap_template"])
        for path in Path(row["terraform_directory"]).rglob("*"):
            if ".terraform" not in path.parts and (path.suffix in {".tf", ".py", ".ps1"} or path.name == ".terraform.lock.hcl"):
                add(path)
        for path in row["sources"].values():
            if path is not None:
                add(path)
    source = runtime.get("runtime_source")
    if source:
        sources[source["path"]] = source["sha256"]
    auxiliary = runtime.get("azure_auxiliary_cleanup")
    if auxiliary is not None:
        authorization = auxiliary.get("authorization", {})
        manifest_path = Path(authorization.get("cohort_manifest_path")
            or auxiliary.get("cohort_manifest_path", ""))
        if (not manifest_path.is_absolute() or manifest_path.is_symlink() or not manifest_path.is_file()):
            raise ValueError("Azure auxiliary cleanup cohort scope manifest is unavailable")
        manifest_hash = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
        if authorization.get("cohort_manifest_sha256", manifest_hash) != manifest_hash:
            raise ValueError("Azure auxiliary cleanup cohort scope manifest changed after runtime validation")
        sources[str(manifest_path)] = manifest_hash
    bundle = getattr(runtime.get("access", {}).get("bootstrap"), "prebuilt_bundle", None)
    if bundle is not None:
        bundle_path = Path(bundle.path)
        if (not bundle_path.is_file() or bundle_path.is_symlink()
                or hashlib.sha256(bundle_path.read_bytes()).hexdigest() != bundle.sha256):
            raise ValueError("prebuilt tool bundle changed after runtime admission validation")
        sources[str(bundle_path)] = bundle.sha256
    effective_runtime = _effective_financial_runtime(runtime)
    effective_auxiliary = effective_runtime.get("azure_auxiliary_cleanup")
    if isinstance(effective_auxiliary, dict):
        effective_auxiliary = dict(effective_auxiliary)
        authorization = effective_auxiliary.pop("authorization", {})
        effective_auxiliary.setdefault("card_path", authorization.get("card_path"))
        effective_auxiliary.setdefault("cohort_manifest_path", authorization.get("cohort_manifest_path"))
        effective_runtime["azure_auxiliary_cleanup"] = effective_auxiliary
    binding = {"implementation_revision": RepositoryGitProvenance().commit(root).value,
        "initialized_revisions": sorted({c.config_provenance.implementation_git_commit.value or ""
                                         for c in children.values()}),
        "runtime_source": source,
        "effective_runtime_sha256": digest(effective_runtime),
        "sources": [{"path": p, "sha256": h} for p, h in sorted(sources.items())]}
    transition_ref = runtime.get("week_source_transition")
    if transition_ref is not None:
        from .week_plan_authority import current_implementation_source_sha256
        from .week_source_transition import execution_source_binding, validate_transition_plan
        transition_path = Path(transition_ref["path"])
        current_source = current_implementation_source_sha256(root)
        transition_plan = validate_transition_plan(transition_path,
            executing_source_sha256=current_source)
        source_identity = execution_source_binding(binding, transition_plan=transition_plan)
        original = transition_plan["original"]
        initialized_commit = original.get("initialized_commit", original["implementation_commit"])
        if (source_identity["execution_revision"] != binding["implementation_revision"]
                or source_identity["initialized_revisions"] != [
                    initialized_commit]):
            raise ValueError("WEEK transition execution/init revisions differ from the approved original and current source")
        binding["execution_source_transition"] = {"path": str(transition_path),
            "sha256": transition_ref["sha256"], "plan_sha256": transition_plan["plan_sha256"],
            "execution_source_sha256": current_source,
            "execution_revision": binding["implementation_revision"],
            "initialized_revision": source_identity["initialized_revisions"][0]}
    return binding


def build_aws_provider_workflows(*, campaign: Any, parent: Any, children: dict[str, Any],
        costs: Any, runtime: dict[str, Any], reservation: Any, ledger: Any,
        runner: Any, clock: Any, stages: Any, private_root: Path) -> dict[str, Any]:
    """Bind one accepted AWS reservation to the existing driver and lifecycle hooks.

    This is intentionally post-reservation: provider settings, deployment
    identity, expiry trigger, private attempt root, and creation claim all bind
    to the ReservationEvidence returned by F11.
    """
    from datetime import timedelta
    from math import ceil
    from .admission import aws_expiry_cost_handoff
    from .contracts.admission import ExpiryRequest
    from .contracts.common import Evidence, Provider, StructuredEvidence, StringEvidence
    from .contracts.deployment import ProviderDeploymentInput
    from .lifecycle_adapters import aws_hooks
    from .orchestration import _remaining_f11_allowance
    from .providers import aws as aws_provider
    from .providers.aws import AwsProviderDriver, AwsRuntimeSettings

    if set(children) != {"aws"} or {str(value) for value in campaign.selected_providers} != {"aws"}:
        raise ValueError("the AWS acceptance factory requires exactly the initialized AWS child")
    child = children["aws"]
    if child.mode != "acceptance" or child.execution_state != "initialized":
        raise ValueError("the AWS acceptance factory requires an unlaunched acceptance child")
    observation = next((item for item in campaign.observations
        if str(getattr(item.provider, "value", item.provider)) == "aws"), None)
    if observation is None:
        raise ValueError("resolved AWS observation is unavailable")
    if (reservation.state != "reserved" or reservation.source_path != costs.source_path
            or reservation.source_sha256 != costs.payload_sha256):
        raise ValueError("accepted AWS reservation differs from refreshed source bytes")
    record = ledger.inspect().get("reservations", {}).get(reservation.reservation_id.value)
    if not isinstance(record, dict):
        raise ValueError("accepted AWS reservation is unavailable in the ledger")
    config = runtime["providers"]["aws"]
    options, sources = config["options"], config["sources"]
    child_root = Path(parent.child_runs[[str(ref.provider) for ref in parent.child_runs].index("aws")].result_path)
    if not child_root.is_absolute():
        child_root = Path.cwd() / child_root
    provenance = child.config_provenance
    deployment = ProviderDeploymentInput.from_observation(observation,
        campaign_id=parent.campaign_id, run_id=child.run_id,
        observation_id=child.observation_id, deployment_id=child.deployment_id,
        bootstrap_template=str(config["bootstrap_template"]),
        terraform_directory=str(config["terraform_directory"]), child_result_path=str(child_root),
        config_sha256=provenance.sha256, resolved_sha256=provenance.resolved_snapshot_sha256,
        implementation_git_commit=provenance.implementation_git_commit,
        design_git_commit=provenance.design_git_commit,
        reservation=Evidence(value=reservation))
    # The resolved campaign retains the configured source digest. AWS runtime
    # validation binds this one handoff to the accepted payload hash domain.
    deployment_data = deployment.model_dump(mode="python")
    admission_data = dict(deployment_data["admission"])
    admission_data["cost_input_sha256"] = StringEvidence(value=reservation.source_sha256)
    deployment_data["admission"] = admission_data
    deployment = ProviderDeploymentInput.model_validate(deployment_data)
    regions = list(dict.fromkeys((observation.vm_a.region, observation.vm_b.region)))
    support = aws_expiry_cost_handoff(costs, sources["expiry_cost_path"], sorted(set(regions)),
        reservation_sha256=reservation.source_sha256)
    remaining = _remaining_f11_allowance(runtime["allowance"], "registration")
    public_key = options["public_key_path"].read_text(encoding="utf-8").strip()
    settings_values = {"account_id": options["account_id"],
        "controller_cidr": options["controller_cidr"], "ami_ids": options["ami_ids"],
        "public_key": public_key, "authentication_reference": options["authentication_reference"],
        "private_state_root": (Path(private_root) / "aws").absolute(),
        "cost_input_id": costs.cost_input_id, "cost_input_sha256": reservation.source_sha256,
        "cost_source_path": reservation.source_path,
        "complete_workflow_cost_handoff": StructuredEvidence(value=support),
        "complete_workflow_remaining_seconds": ceil(remaining.total_seconds),
        "post_registration_workflow_seconds": ceil(_remaining_f11_allowance(
            runtime["allowance"], "preparation").total_seconds),
        "post_provision_workflow_seconds": ceil(_post_provision_seconds(runtime["allowance"])),
        "workflow_profile": runtime.get("workflow_profile"),
        "workflow_cap_started_monotonic": float(record["cap_start_monotonic"])
            if runtime.get("workflow_profile") else None,
        "registration_allowance_seconds": ceil(runtime["allowance"].registration_seconds),
        "provision_allowance_seconds": ceil(runtime["allowance"].provision_seconds),
        "registration_timeout_seconds": runtime.get("provider_registration_timeout_seconds", ceil(runtime["allowance"].registration_seconds))}
    if observation.admission.requires_primary_review:
        review = sources.get("primary_review_path")
        if review is None:
            raise ValueError("AWS scenario requires its source-bound primary review")
        decision = json.loads(review.read_text(encoding="utf-8"))
        declared_path, declared_hash = decision.get("source_path"), decision.get("source_sha256")
        if not isinstance(declared_path, str) or not isinstance(declared_hash, str):
            raise ValueError("AWS primary review must identify its source bytes")
        review_source = (review.parent / declared_path).resolve(strict=True)
        if (review_source.is_symlink() or not review_source.is_file()
                or hashlib.sha256(review_source.read_bytes()).hexdigest() != declared_hash):
            raise ValueError("AWS primary review source hash does not match its bytes")
        settings_values["primary_review_decision"] = StructuredEvidence(value=decision)
    settings = AwsRuntimeSettings(**settings_values,
        iam_settle_seconds=options.get("iam_settle_seconds", 0),
        expiry_role_permissions_boundary_arn=options.get("expiry_role_permissions_boundary_arn"),
        plan_review_timeout_seconds=_plan_review_timeout_seconds(options, runtime.get("workflow_profile")),
        plan_review_admission_path=runtime.get("plan_review_admission_path"),
        cleanup_routine_seconds=600 if runtime.get("workflow_profile") else None,
        cleanup_absence_seconds=60 if runtime.get("workflow_profile") else None)
    driver = AwsProviderDriver(runner, settings, clock=clock.utc_now)
    from .validation_profiles import provider_lead_seconds
    trigger = reservation.expires_at.value - timedelta(seconds=provider_lead_seconds(
        campaign.admission.workflow_profile, "aws", aws_provider.SAFETY_LEAD_SECONDS))
    request = ExpiryRequest(schema_version=2, run_id=child.run_id,
        deployment_id=child.deployment_id, provider=Provider.AWS, action="stop",
        expires_at=Evidence(value=trigger), reservation_id=reservation.reservation_id,
        resource_namespace=aws_provider._namespace(deployment),
        target_selector=driver._target_selector(deployment, driver._regions(deployment)))

    def claim(bound_deployment: Any, _claim_data: Any):
        expiry = bound_deployment.expiry.value
        return ledger.claim_creation(reservation.reservation_id.value, provider=Provider.AWS,
            expiry_requests=[request], expiry_evidence=[expiry])

    from .lifecycle_adapters import RemoteStages
    bound_stages = RemoteStages(prepare=stages.prepare, stabilize=stages.stabilize,
        measure=stages.measure, close=stages.close, retrieve=stages.retrieve, claim=claim,
        cancel=stages.cancel)
    return {"aws": aws_hooks(driver, deployment, request, stages=bound_stages,
        reservation=reservation, claim_data=None)}


def build_runtime(*, campaign: Any, parent: Any, children: dict[str, Any],
        costs: Any, runtime: dict[str, Any], controller_session_id: str,
        runner: Any, clock: Any, private_root: Path, stages: Any = None,
        repository_root: Path | None = None):
    """Build the selected-provider runtime around one source-bound F11 ledger.

    The returned workflow factory is intentionally lazy. ``run_lifecycle``
    calls it with the ReservationEvidence returned by ``BudgetLedger.reserve``.
    """
    from .admission import BudgetLedger
    from .orchestration import SavedLifecycleRecovery, SavedProviderRecovery

    selected = {str(getattr(p, "value", p)) for p in campaign.selected_providers}
    if set(children) != selected or set(runtime["providers"]) != selected:
        raise ValueError("the production runtime requires exactly the initialized selected-provider set")
    if any(child.execution_state != "initialized" or child.mode != campaign.mode
            for child in children.values()):
        raise ValueError("the production runtime requires matching unlaunched initialized children")
    if runtime.get("archive_sink") is not None:
        _validate_archive_staging_readiness(runtime["archive_sink"])
    ledger = BudgetLedger(runtime["ledger"]["path"], scope_id=runtime["ledger"]["scope_id"],
        utc_now=clock.utc_now, monotonic_now=clock.monotonic,
        controller_session_id=controller_session_id)
    # Invalid authority or unsourced transfer terms must not initialize a new
    # accounting file.
    from .financial_controls import validate_paid_financial_plan
    pending_request, pending_plan = build_admission_request(campaign=campaign, parent=parent,
        children=children, costs=costs, runtime=runtime, controller_session_id=controller_session_id)
    validate_paid_financial_plan(pending_plan, pending_request, scope_id=ledger.scope_id, now=clock.utc_now())
    if pending_plan.execution_scope == "paid_request" and not callable(getattr(runner, "run_bounded_copy", None)):
        from .financial_controls import FinancialError
        raise FinancialError("financial_transfer_transport_unavailable")
    replacement_bundle = None
    replacement_card_source = pending_plan.prerequisites.get("paid_authorization", {})
    if (runtime.get("workflow_profile") == "all_cloud_calibration_v1"
            and isinstance(replacement_card_source, Mapping)):
        from .financial_controls import FinancialAuthorization, Source
        card_source = Source(path=replacement_card_source.get("source_path"),
            sha256=replacement_card_source.get("source_sha256"))
        card = FinancialAuthorization.model_validate(card_source.json())
        decision = card.cal_replacement_decision
        if decision is not None:
            runtime_authority = Source.model_validate(
                runtime.get("calibration_plan_authority_source", {}))
            if (runtime_authority != decision.source
                    or runtime.get("calibration_manual_review_fallback") is not False
                    or runtime.get("measurement_start_barrier", {}).get("start_policy") != "independent_ready"
                    or decision.stage_id != runtime.get("observer", {}).get("stage_id")
                    or decision.run_ids != {provider: child.run_id
                        for provider, child in children.items()}
                    or decision.normalized_cost_sha256 != costs.payload_sha256
                    or card.price.path != costs.source_path
                    or card.price.sha256 != costs.payload_sha256):
                raise ValueError("CAL replacement card differs from the exact runtime stage, children, cost, or Source 02")
            replacement_bundle = {"source": decision.source.model_dump(mode="json"),
                "expected_closed_ledger": {"revision": decision.closed_ledger_revision,
                    "sha256": decision.closed_ledger_sha256},
                "prior_reservation_id": decision.predecessor_reservation_id,
                "financial_authorization_sha256": card_source.sha256,
                "normalized_cost_sha256": costs.payload_sha256}
    if not ledger.path.exists():
        if replacement_bundle is not None:
            raise ValueError("CAL replacement requires the existing closed ledger and cannot initialize a new ledger")
        if runtime["ledger"]["initialize_if_missing"] is not True:
            raise ValueError("ledger is missing and runtime configuration forbids initialization")
        ledger.initialize(costs)
    if replacement_bundle is not None:
        # The typed card and current dated quote are already bound by the
        # canonical paid-plan snapshot above. Derive only the ledger API's
        # minimal review envelope from those same validated cost bytes.
        review = {"evidence_id": f"cal-replacement-cost-{replacement_bundle['normalized_cost_sha256']}",
            "source_path": costs.source_path, "source_sha256": costs.payload_sha256,
            "reviewed_payload_sha256": costs.payload_sha256,
            "scope_id": ledger.scope_id, "status": "reviewed"}
        ledger.reconcile_cost_source(costs, review,
            cal_replacement_financial_decision=replacement_bundle,
            financial_plans=[(pending_plan, pending_request)])
    request, plan = build_admission_request(campaign=campaign, parent=parent, children=children,
        costs=costs, runtime=runtime, ledger_state=ledger.inspect(),
        controller_session_id=controller_session_id)

    cleanup_references: dict[str, str] = {}
    def workflow_factory(reservation: Any):
        _bind_actual_week_reservation_expiry(runtime, reservation)
        week_mode = runtime.get("week_plan_authority") is not None
        machine_authority = (runtime.get("week_plan_authority")
            or runtime.get("day_plan_authority")
            or runtime.get("calibration_plan_authority")
            or runtime.get("acceptance_plan_authority"))
        if machine_authority is not None:
            machine_authority = {**machine_authority,
                "private_root": str(Path(private_root).resolve(strict=True))}
            if week_mode:
                runtime["week_plan_authority"] = machine_authority
            if week_mode:
                machine_authority["reservation_id"] = reservation.reservation_id.value
                machine_authority["reservation_expires_at"] = reservation.expires_at.value.isoformat()
                machine_authority["financial_end_utc"] = reservation.expires_at.value.isoformat()
            else:
                machine_authority["reservation_expires_at"] = reservation.expires_at.value.isoformat()
            if machine_authority.get("authority_type") in {
                    "cal-replacement-saved-plan-v1", "day-diagnostic-saved-plan-v1"}:
                machine_authority["authority_ref"] = {**machine_authority["authority_ref"],
                    "reservation_expires_at": reservation.expires_at.value.isoformat()}
        actual_stages = stages
        if actual_stages is None:
            from .lifecycle_remote import build_provider_remote_stages
            observer_callback = _observer_progress_callback(runtime.get("observer"))
            checkpoint_callback = None
            checkpoint_settings = runtime.get("day_checkpoint")
            if checkpoint_settings is not None and checkpoint_settings.get("enabled"):
                from .day_checkpoint_runtime import build_day_checkpoint_callback
                from .lifecycle_remote import acquire_day_checkpoint_sources
                def acquire_checkpoint(**kwargs):
                    kwargs["context"].update({"runner": runner, "clock": clock,
                        "workspace": runtime["access"]["bootstrap"].workspace})
                    return acquire_day_checkpoint_sources(**kwargs)
                checkpoint_callback = build_day_checkpoint_callback(checkpoint_settings,
                    acquire=acquire_checkpoint, monotonic=clock.monotonic, utc_now=clock.utc_now)
            actual_stages = {}
            for provider, child in children.items():
                actual_stages[provider] = build_provider_remote_stages(provider=provider,
                    campaign=campaign, parent=parent, children=children, runtime=runtime,
                    ledger=ledger, reservation=reservation, runner=runner, clock=clock,
                    repository_root=repository_root or Path.cwd(),
                    recovery_path=Path(private_root) / "lifecycle-recovery.json",
                    archive_sink=runtime.get("archive_sink"),
                    observer_progress_callback=observer_callback,
                    day_checkpoint_callback=checkpoint_callback,
                    sleep=runtime.get("sleep", __import__("time").sleep))
        workflows = build_provider_workflows(campaign=campaign, parent=parent,
            children=children, costs=costs, runtime=runtime, reservation=reservation,
            ledger=ledger, runner=runner, clock=clock, stages=actual_stages,
            private_root=private_root, cleanup_references=cleanup_references,
            acceptance_plan_authority=(None if week_mode else machine_authority),
            week_plan_authority=(machine_authority if week_mode else None))

        # A normal provider cleanup must close the same F11 liability that a
        # cleanup-only restart would reconcile. Keep this in the production
        # factory so default hooks cannot clear their journal flags on native
        # deletion alone.
        from dataclasses import replace
        from .lifecycle_cleanup import reconcile_saved_cleanup_result
        from .orchestration import SavedLifecycleRecovery

        def bind_cleanup_reconcile(provider: str, resource_ids):
            def reconcile(native_result):
                saved_recovery = SavedLifecycleRecovery.validate_unique(
                    json.loads((Path(private_root) / "lifecycle-recovery.json").read_text(encoding="utf-8")))
                rows = [row for row in saved_recovery.providers if row.provider == provider]
                if len(rows) != 1:
                    raise ValueError("normal cleanup cannot identify its saved provider recovery record")
                reconciliation = reconcile_saved_cleanup_result(rows[0], native_result,
                    recovery=saved_recovery, ledger=ledger, utc_now=clock.utc_now,
                    provider_resource_ids=(resource_ids() if resource_ids is not None else None))
                ledger.reconcile(reconciliation["ledger_event"])
                reconciled_reservation = ledger.inspect().get("reservations", {}).get(
                    saved_recovery.reservation_id, {})
                if reconciled_reservation.get("provider_cleanup", {}).get(provider) is not True:
                    raise RuntimeError("F11 ledger did not durably acknowledge provider cleanup")
                if reconciliation["absence_proved"] is not True:
                    raise RuntimeError("normal cleanup did not prove source-bound resource absence")
            return reconcile

        return {provider: replace(hooks, cleanup_reconcile=bind_cleanup_reconcile(
            provider, hooks.cleanup_resource_ids))
            for provider, hooks in workflows.items()}

    def recovery_factory(reservation: Any, _workflows: Any):
        providers = []
        for provider, child in children.items():
            if provider == "aws":
                private_provider_root = (Path(private_root) / "aws").absolute()
                from .providers.aws import _namespace
                namespace = _namespace(child)
                journal = private_provider_root / namespace / child.run_id / child.deployment_id / "attempt.json"
            elif provider == "gcp":
                prefix = hashlib.sha256(child.run_id.encode()).hexdigest()[:12]
                journal = Path(private_root) / "gcp" / prefix / child.run_id / child.deployment_id / "attempt.json"
            else:
                journal = Path(private_root) / "azure" / child.run_id / child.deployment_id / "recovery.json"
            providers.append(SavedProviderRecovery(provider=provider, deployment_id=child.deployment_id,
                journal_reference=str(journal), expiry_registered=False,
                creation_may_have_started=False, cleanup_open=True,
                cleanup_settings_reference=cleanup_references.get(provider, str(
                    Path(private_root) / "f09-cleanup" / provider /
                    f"{child.run_id}-{child.deployment_id}.json"))))
        return SavedLifecycleRecovery(schema_version=1, attempt_id=parent.campaign_id,
            controller_session_id=controller_session_id,
            reservation_id=reservation.reservation_id.value,
            ledger_path=str(ledger.path), ledger_scope_id=ledger.scope_id,
            providers=providers, retry_consumed_ids=[])

    return {"ledger": ledger, "request": request, "plan": plan,
        "allowance": runtime["allowance"], "workflow_factory": workflow_factory,
        "recovery_factory": recovery_factory,
        "recovery_path": Path(private_root) / "lifecycle-recovery.json"}



def _provider_machine_authority(authority: dict[str, Any] | None, provider: str) -> dict[str, Any] | None:
    """Bind the opt-in authority to one of the exact paired acceptance children."""
    if authority is None:
        return None
    if authority.get("authority_type") in {
            "cal-replacement-saved-plan-v1", "day-diagnostic-saved-plan-v1"}:
        from .calibration_plan_authority import (
            _digest, validate_instruction_source, validate_day_instruction_source,
            AUTHORITY_TYPE, DAY_AUTHORITY_TYPE)
        day_mode = authority.get("authority_type") == DAY_AUTHORITY_TYPE
        expected_type = DAY_AUTHORITY_TYPE if day_mode else AUTHORITY_TYPE
        expected_entry = "DAY" if day_mode else "CAL-S1"
        reference = authority.get("authority_ref")
        path = Path(reference.get("path", "")) if isinstance(reference, dict) else Path("")
        if (provider not in {"aws", "azure", "gcp"} or not isinstance(reference, dict)
                or _digest(path) != reference.get("sha256")):
            raise ValueError("CAL machine authority is missing or changed before provider setup")
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("CAL machine authority is unreadable before provider setup") from exc
        (validate_day_instruction_source if day_mode else validate_instruction_source)(
            payload.get("source_ref"))
        provider_roots = payload.get("providers", {}).get(provider, {})
        expected = {"aws": {"safety", "pair"}, "azure": {"expiry", "pair"},
            "gcp": {"protection", "pair"}}[provider]
        if (payload.get("authority_type") != expected_type
                or payload.get("entry_id") != expected_entry
                or not isinstance(provider_roots, dict)
                or set(provider_roots.get("roots", {})) != expected):
            raise ValueError("CAL machine authority does not bind this provider's exact root set")
        return {**payload, "authority_type": expected_type,
            "authority_ref": {**reference, "path": str(path)},
            "entry_id": expected_entry,
            # These values are bound only after the one F11 admission and must
            # survive per-provider authority derivation for plan checks.
            "private_root": authority.get("private_root"),
            "reservation_expires_at": authority.get("reservation_expires_at")}
    if provider not in {"aws", "azure", "gcp"}:
        raise ValueError("machine saved-plan authority does not permit this provider")
    if authority.get("entry_id") not in {"V-S1", "V-S3"}:
        raise ValueError("machine saved-plan authority does not permit this acceptance entry")
    reference = authority.get("authority_ref")
    path = Path(reference.get("path", "")) if isinstance(reference, dict) else Path("")
    if (not isinstance(reference, dict) or path.is_symlink() or not path.is_file()
            or hashlib.sha256(path.read_bytes()).hexdigest() != reference.get("sha256")):
        raise ValueError("acceptance machine authority is missing or changed before provider setup")
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("acceptance machine authority is unreadable before provider setup") from exc
    entries = document.get("entries") if isinstance(document, dict) else None
    if (not isinstance(entries, dict) or set(entries) != {"V-S1", "V-S3"}
            or any(not isinstance(row, dict) or set(row.get("providers", {})) != {"aws", "azure", "gcp"}
                for row in entries.values())
            or provider not in entries[authority["entry_id"]]["providers"]):
        raise ValueError("acceptance machine authority does not bind both parents and all six providers")
    return authority


def _provider_week_authority(authority: dict[str, Any] | None, provider: str) -> dict[str, Any] | None:
    """Validate the frozen full-campaign authority before deriving a provider plan gate."""
    if authority is None:
        return None
    from .week_plan_authority import AUTHORITY_TYPE
    reference = authority.get("path")
    path = Path(reference) if isinstance(reference, str) else Path("")
    if (provider not in {"aws", "azure", "gcp"}
            or authority.get("authority_type") not in {None, AUTHORITY_TYPE}
            or path.is_symlink() or not path.is_file()
            or hashlib.sha256(path.read_bytes()).hexdigest() != authority.get("sha256")):
        raise ValueError("WEEK machine authority is missing or changed before provider setup")
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("WEEK machine authority is unreadable before provider setup") from exc
    entry_id = authority.get("entry_id")
    entry = next((row for row in document.get("campaign_entries", [])
        if isinstance(row, dict) and row.get("entry_id") == entry_id), None)
    lifetime_cap = document.get("workflow_lifetime_cap_seconds")
    if (document.get("authority_type") != AUTHORITY_TYPE or document.get("approval_status") != "approved"
            or entry is None or provider not in entry.get("providers", [])
            or type(lifetime_cap) is not int or lifetime_cap != authority.get("workflow_lifetime_cap_seconds")
            or entry.get("workflow_lifetime_cap_seconds") != lifetime_cap
            or authority.get("stage_id") != document.get("stage_id")
            or authority.get("draft_sha256") != document.get("draft_sha256")
            or authority.get("campaign_scope_sha256") != document.get("campaign_scope_sha256")):
        raise ValueError("WEEK machine authority does not admit this original provider entry")
    return {**authority, "authority_type": AUTHORITY_TYPE}

def build_provider_workflows(*, campaign: Any, parent: Any, children: dict[str, Any],
        costs: Any, runtime: dict[str, Any], reservation: Any, ledger: Any,
        runner: Any, clock: Any, stages: dict[str, Any] | None, private_root: Path,
        cleanup_references: dict[str, str] | None = None,
        cleanup_only: bool = False,
        acceptance_plan_authority: dict[str, Any] | None = None,
        week_plan_authority: dict[str, Any] | None = None) -> dict[str, Any]:
    """Bind every selected provider to one accepted F11 reservation and claim barrier."""
    from datetime import timedelta
    from math import ceil
    from .contracts.admission import ExpiryRequest
    from .contracts.common import Evidence, Provider, StringEvidence, StructuredEvidence
    from .contracts.deployment import ProviderDeploymentInput
    from .lifecycle_adapters import RemoteStages, aws_hooks, azure_hooks, gcp_hooks
    from .orchestration import _remaining_f11_allowance
    from .providers import aws as aws_provider
    from .providers.aws import AwsProviderDriver, AwsRuntimeSettings
    from .providers.gcp import GcpProviderDriver, GcpRuntimeSettings
    from .admission import aws_expiry_cost_handoff
    from .admission import validate_timing_profile_allowance
    from .admission import validate_workflow_profile_allowance
    from .lifecycle_cleanup import save_cleanup_settings
    from . import azure_provider

    selected = {str(getattr(p, "value", p)) for p in campaign.selected_providers}
    validate_timing_profile_allowance(campaign.admission.timing_profile, runtime["allowance"], selected)
    validate_workflow_profile_allowance(campaign.admission.workflow_profile, runtime["allowance"], selected)
    if (set(children) != selected
            or (not cleanup_only and (stages is None or set(stages) != selected))
            or (cleanup_only and stages is not None)):
        raise ValueError("runtime workflows, stages and initialized provider set must match")
    if (reservation.state != "reserved" or reservation.source_path != costs.source_path
            or reservation.source_sha256 != costs.payload_sha256):
        raise ValueError("accepted reservation differs from exact refreshed cost bytes")
    record = ledger.inspect().get("reservations", {}).get(reservation.reservation_id.value)
    if not isinstance(record, dict) or record.get("session") != ledger.controller_session_id:
        raise ValueError("accepted reservation or controller session is unavailable")
    refs = {str(ref.provider): ref for ref in parent.child_runs}
    observations = {str(getattr(item.provider, "value", item.provider)): item
        for item in campaign.observations}
    deployments = {}
    requests = {}
    options_by_provider = {}
    for provider, child in children.items():
        provider_authority = _provider_machine_authority(acceptance_plan_authority, provider)
        provider_week_authority = _provider_week_authority(week_plan_authority, provider)
        week_registration_timeout = (min(600, ceil(runtime["allowance"].registration_seconds))
            if provider_week_authority is not None else None)
        if child.mode != campaign.mode or child.execution_state != "initialized":
            raise ValueError("default provider factory requires matching unlaunched initialized children")
        row = runtime["providers"][provider]
        observation = observations[provider]
        child_root = Path(refs[provider].result_path)
        if not child_root.is_absolute():
            child_root = Path.cwd() / child_root
        deployment = ProviderDeploymentInput.from_observation(observation,
            campaign_id=parent.campaign_id, run_id=child.run_id,
            observation_id=child.observation_id, deployment_id=child.deployment_id,
            bootstrap_template=str(row["bootstrap_template"]),
            terraform_directory=str(row["terraform_directory"]),
            child_result_path=str(child_root),
            config_sha256=child.config_provenance.sha256,
            resolved_sha256=child.config_provenance.resolved_snapshot_sha256,
            implementation_git_commit=child.config_provenance.implementation_git_commit,
            design_git_commit=child.config_provenance.design_git_commit,
            reservation=Evidence(value=reservation))
        if provider in {"aws", "gcp"}:
            data = deployment.model_dump(mode="python")
            admission = dict(data["admission"])
            admission["cost_input_sha256"] = StringEvidence(value=reservation.source_sha256)
            data["admission"] = admission
            deployment = ProviderDeploymentInput.model_validate(data)
        elif provider == "azure":
            # F11 reserves a distinct provisioning component. Keep the
            # configured per-deployment ceiling when it is tighter, while
            # preserving the smaller admitted component as the effective
            # provider-call bound.
            provision_ceiling = float(runtime["allowance"].provision_seconds)
            configured = deployment.provisioning_timeout_seconds
            effective = min(float(configured) if configured is not None else provision_ceiling,
                provision_ceiling)
            if not math.isfinite(effective) or effective < 1:
                raise ValueError("F11 Azure provision allowance must provide at least one whole second")
            deployment = deployment.model_copy(update={"provisioning_timeout_seconds":int(effective)})
        deployments[provider] = deployment
        config = row["options"]
        if provider == "aws":
            namespace = aws_provider._namespace(deployment)
            from .validation_profiles import provider_lead_seconds
            trigger = reservation.expires_at.value - timedelta(seconds=provider_lead_seconds(
                campaign.admission.workflow_profile, "aws", aws_provider.SAFETY_LEAD_SECONDS))
            expiry_fixture = row["sources"]["expiry_cost_path"]
            support = aws_expiry_cost_handoff(costs, expiry_fixture,
                sorted(set((observation.vm_a.region, observation.vm_b.region))),
                reservation_sha256=reservation.source_sha256, config_id=campaign.config_id)
            settings_args = {"account_id": config["account_id"], "controller_cidr": config["controller_cidr"],
                "ami_ids": config["ami_ids"], "public_key": config["public_key_path"].read_text().strip(),
                "authentication_reference": config["authentication_reference"],
                "private_state_root": (Path(private_root) / "aws").absolute(),
                "cost_input_id": costs.cost_input_id, "cost_input_sha256": reservation.source_sha256,
                "cost_source_path": reservation.source_path,
                "complete_workflow_cost_handoff": StructuredEvidence(value=support),
                "complete_workflow_remaining_seconds": ceil(_remaining_f11_allowance(
                    runtime["allowance"], "registration").total_seconds),
                "post_registration_workflow_seconds": ceil(_remaining_f11_allowance(
                    runtime["allowance"], "preparation").total_seconds),
                "post_provision_workflow_seconds": ceil(_post_provision_seconds(runtime["allowance"])),
                "workflow_profile": runtime.get("workflow_profile"),
                "workflow_cap_started_monotonic": float(record["cap_start_monotonic"])
                    if runtime.get("workflow_profile") else None,
                "registration_allowance_seconds": ceil(runtime["allowance"].registration_seconds),
                "provision_allowance_seconds": ceil(runtime["allowance"].provision_seconds),
                "registration_timeout_seconds": runtime.get("provider_registration_timeout_seconds",
                    week_registration_timeout if week_registration_timeout is not None
                    else ceil(runtime["allowance"].registration_seconds))}
            if observation.admission.requires_primary_review:
                review = row["sources"].get("primary_review_path")
                if review is None: raise ValueError("AWS scenario requires source-bound primary review")
                settings_args["primary_review_decision"] = StructuredEvidence(value=_read_review_decision(review))
            settings = AwsRuntimeSettings(**settings_args,
                iam_settle_seconds=config.get("iam_settle_seconds", 0),
                expiry_role_permissions_boundary_arn=config.get("expiry_role_permissions_boundary_arn"),
                plan_review_timeout_seconds=_plan_review_timeout_seconds(config, runtime.get("workflow_profile")),
                plan_review_admission_path=runtime.get("plan_review_admission_path"),
                acceptance_plan_authority=provider_authority,
                week_plan_authority=provider_week_authority,
                cleanup_routine_seconds=600 if runtime.get("workflow_profile") else None,
                cleanup_absence_seconds=60 if runtime.get("workflow_profile") else None)
            driver = AwsProviderDriver(runner, settings, clock=clock.utc_now)
            requests[provider] = ExpiryRequest(schema_version=2, run_id=child.run_id,
                deployment_id=child.deployment_id, provider=Provider.AWS, action="stop",
                expires_at=Evidence(value=trigger), reservation_id=reservation.reservation_id,
                resource_namespace=namespace,
                target_selector=driver._target_selector(deployment, driver._regions(deployment)))
            if cleanup_references is not None:
                cleanup_references[provider] = str(save_cleanup_settings(provider=provider,
                    deployment=deployment, request=requests[provider], reservation=reservation,
                    provider_lead_seconds=(reservation.expires_at.value - requests[provider].expires_at.value).total_seconds(),
                    settings=settings, private_root=Path(private_root)))
            options_by_provider[provider] = (driver, None)
        elif provider == "gcp":
            from .providers.gcp import SAFETY_LEAD_SECONDS
            from .validation_profiles import provider_lead_seconds
            sources = row["sources"]
            handoff = json.loads(sources["workflow_cost_handoff_path"].read_text())
            support_evidence = json.loads(sources["support_cost_path"].read_text())
            settings_args = {"project_id": config["project_id"], "controller_cidr": config["controller_cidr"],
                "images": config["images"], "public_key": config["public_key_path"].read_text().strip(),
                "authentication_reference": config["authentication_reference"],
                "private_state_root": (Path(private_root) / "gcp").absolute(),
                "cost_input_id": costs.cost_input_id, "cost_input_sha256": reservation.source_sha256,
                "cost_source_path": reservation.source_path,
                "complete_workflow_cost_handoff": StructuredEvidence(value=handoff),
                "support_cost_evidence": StructuredEvidence(value=support_evidence),
                "complete_workflow_remaining_seconds": float(runtime["allowance"].total_seconds),
                "workflow_cap_started_monotonic": float(record["cap_start_monotonic"]),
                "registration_allowance_seconds": float(runtime["allowance"].registration_seconds),
                "provision_allowance_seconds": float(runtime["allowance"].provision_seconds)}
            if observation.admission.requires_primary_review:
                review = sources.get("primary_review_path")
                if review is None: raise ValueError("GCP scenario requires source-bound primary review")
                settings_args["primary_review_decision"] = StructuredEvidence(value=_read_review_decision(review))
            settings = GcpRuntimeSettings(**settings_args,
                registration_timeout_seconds=runtime.get("provider_registration_timeout_seconds",
                    week_registration_timeout if week_registration_timeout is not None else 180),
                plan_review_timeout_seconds=_plan_review_timeout_seconds(config, runtime.get("workflow_profile")),
                plan_review_admission_path=runtime.get("plan_review_admission_path"),
                acceptance_plan_authority=provider_authority,
                week_plan_authority=provider_week_authority)
            driver = GcpProviderDriver(runner, settings, clock=clock.utc_now,
                monotonic_clock=clock.monotonic)
            trigger = reservation.expires_at.value - timedelta(seconds=provider_lead_seconds(
                campaign.admission.workflow_profile, "gcp", SAFETY_LEAD_SECONDS))
            requests[provider] = ExpiryRequest(schema_version=2, run_id=child.run_id,
                deployment_id=child.deployment_id, provider=Provider.GCP, action="stop",
                expires_at=Evidence(value=trigger), reservation_id=reservation.reservation_id,
                resource_namespace=child.run_id,
                target_selector=f"project={settings.project_id};run_id={child.run_id};deployment_id={child.deployment_id};roles=vm_a,vm_b")
            if cleanup_references is not None:
                cleanup_references[provider] = str(save_cleanup_settings(provider=provider,
                    deployment=deployment, request=requests[provider], reservation=reservation,
                    provider_lead_seconds=(reservation.expires_at.value - requests[provider].expires_at.value).total_seconds(),
                    settings=settings, private_root=Path(private_root)))
            options_by_provider[provider] = (driver, None)
        else:
            lead = float(runtime["allowance"].provider_leads_seconds[provider])
            trigger = reservation.expires_at.value - timedelta(seconds=lead)
            cap_end = float(record["cap_start_monotonic"]) + float(record["cap_seconds"])
            # Preserve the original monotonic cap and clamp against UTC using
            # monotonic-before-UTC sampling. This also handles old reservations
            # whose original sequential samples gave them a slightly later cap.
            anchor_mono = clock.monotonic()
            anchor_utc = clock.utc_now()
            cap_end = min(cap_end, anchor_mono +
                (reservation.expires_at.value - anchor_utc).total_seconds())
            attempt_root = (Path(private_root) / "azure" / child.run_id / child.deployment_id).absolute()
            price = json.loads(row["sources"]["expiry_cost_path"].read_text())
            admission_evidence = {"reservation_id": reservation.reservation_id.value,
                "source_sha256": reservation.source_sha256, "priority": deployment.admission.priority,
                "outstanding_cleanup": False}
            if observation.admission.requires_primary_review:
                review = row["sources"].get("primary_review_path")
                if review is None: raise ValueError("Azure scenario requires source-bound primary review")
                _read_review_decision(review)
                admission_evidence["priority_review_reference"] = str(review)
            options = azure_provider.AzureRuntimeOptions(subscription_id=config["subscription_id"],
                tenant_id=config["tenant_id"], controller_cidr=config["controller_cidr"],
                attempt_root=attempt_root, authentication_reference=config["authentication_reference"],
                ssh_public_key=config["ssh_public_key_path"].read_text().strip(),
                selected_image=config["selected_image"],
                complete_workflow_seconds=float(runtime["allowance"].total_seconds),
                post_registration_workflow_seconds=float(_remaining_f11_allowance(
                    runtime["allowance"], "preparation").total_seconds),
                cap_deadline_monotonic=cap_end,
                cap_started_monotonic=float(record["cap_start_monotonic"]),
                admission_evidence=admission_evidence,
                timing_profile=deployment.admission.timing_profile,
                workflow_profile=deployment.admission.workflow_profile,
                cleanup_timing_path=(Path(private_root) / "azure-cleanup-timing" / child.run_id
                    / f"{child.deployment_id}.json") if (deployment.admission.timing_profile or deployment.admission.workflow_profile) else None,
                profile_allowance=({"registration_seconds": float(runtime["allowance"].registration_seconds),
                    "provision_seconds": float(runtime["allowance"].provision_seconds),
                    "readiness_seconds": float(runtime["allowance"].readiness_seconds),
                    "stabilization_seconds": float(runtime["allowance"].stabilization_seconds),
                    "measurement_seconds": float(runtime["allowance"].measurement_seconds),
                    "measurement_shutdown_seconds": float(runtime["allowance"].measurement_shutdown_seconds),
                    "retrieval_seconds": float(runtime["allowance"].retrieval_seconds),
                    "cleanup_seconds": float(runtime["allowance"].cleanup_seconds),
                    "azure_provider_lead_seconds": float(runtime["allowance"].provider_leads_seconds["azure"])}
                    if (deployment.admission.timing_profile or deployment.admission.workflow_profile) else None),
                retry_end_at=reservation.expires_at.value, poll_seconds=config["poll_seconds"],
                command_timeout_seconds=config["command_timeout_seconds"], expiry_cost_input=price,
                plan_review_timeout_seconds=_plan_review_timeout_seconds(config, runtime.get("workflow_profile")),
                plan_review_admission_path=runtime.get("plan_review_admission_path"),
                acceptance_plan_authority=provider_authority,
                week_plan_authority=provider_week_authority,
                azure_auxiliary_cleanup=_azure_auxiliary_for_child(runtime, child, deployment))
            name, ids = azure_provider._validate_request(deployment, options,
                reservation.cap_started_at.value, None, check_live_clock=False)
            requests[provider] = ExpiryRequest(schema_version=2, run_id=child.run_id,
                deployment_id=child.deployment_id, provider=Provider.AZURE, action="deallocate",
                expires_at=Evidence(value=trigger), reservation_id=reservation.reservation_id,
                resource_namespace=name, target_selector=";".join(ids))
            if cleanup_references is not None:
                cleanup_references[provider] = str(save_cleanup_settings(provider=provider,
                    deployment=deployment, request=requests[provider], reservation=reservation,
                    provider_lead_seconds=lead, settings=options, private_root=Path(private_root)))
            if not cleanup_only:
                # Local recovery and original Terraform inputs must exist before
                # the advancing-clock preflight can fail. No provider calls here.
                azure_provider.prepare_recovery(deployment, options, clock=clock.monotonic,
                    utc_now=clock.utc_now, timing_origin=(anchor_mono, anchor_utc))
                azure_provider._validate_request(deployment, options, clock.utc_now(), clock.monotonic())
            options_by_provider[provider] = (options, None)

    if cleanup_only:
        # Return only source-derived target inputs. This path does not create
        # provider journals, settings snapshots, expiry registrations or VMs.
        return {provider: {"deployment": deployments[provider],
            "expiry_request": requests[provider],
            "driver_or_options": options_by_provider[provider][0]}
            for provider in children}

    protected: dict[str, Any] = {}
    def on_protected(provider: str, evidence: Any) -> None:
        if provider not in requests or provider in protected:
            raise ValueError("provider protection evidence is duplicate or outside the selected set")
        protected[provider] = evidence
    def claim(deployment: Any, _data: Any):
        provider = str(getattr(deployment.provider, "value", deployment.provider))
        if set(protected) != selected:
            return ledger.claim_creation(reservation.reservation_id.value, provider=Provider(provider),
                expiry_requests=[], expiry_evidence=[])
        return ledger.claim_creation(reservation.reservation_id.value, provider=Provider(provider),
            expiry_requests=[requests[key] for key in sorted(requests)],
            expiry_evidence=[protected[key] for key in sorted(protected)])

    workflows = {}
    for provider in children:
        source_stage = stages[provider]
        stage = RemoteStages(prepare=source_stage.prepare, stabilize=source_stage.stabilize,
            measure=source_stage.measure, close=source_stage.close,
            retrieve=source_stage.retrieve, claim=claim, cancel=source_stage.cancel)
        deployment, request = deployments[provider], requests[provider]
        driver_or_options, _ = options_by_provider[provider]
        if provider == "aws":
            workflows[provider] = aws_hooks(driver_or_options, deployment, request,
                stages=stage, reservation=reservation, on_protected=on_protected)
        elif provider == "gcp":
            workflows[provider] = gcp_hooks(driver_or_options, deployment, request,
                stages=stage, reservation=reservation, on_protected=on_protected)
        else:
            workflows[provider] = azure_hooks(deployment, request,
                options=driver_or_options, runner=runner, stages=stage, reservation=reservation,
                clock=clock.monotonic, utc_now=clock.utc_now, on_protected=on_protected)
    return workflows
