"""Translate one operator YAML file into existing, source-bound runtime contracts.

This module prepares local contracts and runs bounded read-only identity checks.
It never grants a missing approval or creates cloud resources.
"""
from __future__ import annotations

import copy
import csv
import hashlib
import io
import json
import math
import shutil
import sys
import ipaddress
import uuid
import re
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_CEILING, InvalidOperation
from pathlib import Path
from typing import Any

import yaml

from .admission import (COST_COMPONENTS, WorkflowAllowance, minimum_protocol_seconds,
    rounded_provider_cost_total)
from .config import resolve_campaign
from .contracts.common import ExperimentMode
from .manifests import initialize_campaign
from .paths import atomic_write_json, write_exclusive
from .scheduling import load_schedule
from .campaign_identity import check_provider_identities
from .storage_admission import validate_storage_review
from .validation_profiles import (ACCEPTANCE_PROFILE, CALIBRATION_PROFILE,
    DAY_26H_PROFILE, DAY_27H_PROFILE, DAY_PROFILES, FAILURE_PROFILE, PROFILE_SPECS, profile_allowance, profile_spec)

STAGES = {"acceptance", "calibration", "day", "week"}
CONFIGS = {
    "s1_acceptance": "configs/tests/exp-903-three-provider-smoke.yaml",
    "aws_failure": "configs/tests/exp-900-single-provider-north.yaml",
    "azure_failure": "configs/tests/azure-901-single-provider-north.yaml",
    "gcp_failure": "configs/tests/exp-902-gcp-single-provider-north.yaml",
    "s3_acceptance": "configs/experiments/exp-003-placement-optimization.yaml",
    "calibration": "configs/experiments/exp-001-calibration.yaml",
    "day": "configs/experiments/exp-001-diagnostic-day.yaml",
    "s1": "configs/experiments/exp-001-multi-provider.yaml",
    "s3": "configs/experiments/exp-003-placement-optimization.yaml",
}
WINDOWS = ("night", "morning", "afternoon", "evening")
ROLLING_DEC9_CALENDAR = "rolling_dec9_2026_v1"
ROLLING_DEC9_FIRST_DAY = "2026-12-02"
ROLLING_DEC9_LIFETIME_CAP_SECONDS = 4200
ROLLING_DEC9_WINDOWS = {"night": "00:00:00", "morning": "06:00:00",
    "afternoon": "12:00:00", "evening": "18:00:00"}


class _UniqueLoader(yaml.SafeLoader):
    pass


def _mapping(loader, node, deep=False):
    pairs = loader.construct_pairs(node, deep=deep)
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate YAML key: {key}")
        result[key] = value
    return result


_UniqueLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _mapping)


def load_operator_settings(path: Path) -> dict[str, Any]:
    path = Path(path).resolve(strict=True)
    value = yaml.load(path.read_text(), Loader=_UniqueLoader)
    if not isinstance(value, dict) or value.get("schema_version") != 1:
        raise ValueError("operator settings require schema_version: 1")
    value["_settings_path"] = str(path)
    return value


def _path(value: Any, label: str, *, file=False) -> Path:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"set {label} to a real absolute path")
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError(f"{label} must be an absolute path without parent traversal")
    if any(p.is_symlink() for p in (path, *path.parents)):
        raise ValueError(f"{label} cannot traverse symlinks")
    if file and not path.is_file():
        raise ValueError(f"missing {label}: {path}")
    return path


def _sha(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _utc(value: Any, label: str) -> datetime:
    try:
        result = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"set {label} from reviewed stage timing evidence") from exc
    if result.tzinfo is None:
        raise ValueError(f"{label} requires an explicit UTC offset")
    return result.astimezone(timezone.utc)


def _now(clock):
    return (clock.utc_now() if hasattr(clock, "utc_now") else clock()).astimezone(timezone.utc)


def _selected(plan, settings=None):
    stage = plan.get("stage")
    if stage not in STAGES:
        raise ValueError("stage must be acceptance, calibration, day or week")
    calendar_variant = plan.get("calendar_variant")
    if calendar_variant is not None and (stage != "week" or calendar_variant != ROLLING_DEC9_CALENDAR):
        raise ValueError("unsupported campaign calendar_variant")
    if stage == "acceptance":
        from .failure_waiver import source_waiver
        if source_waiver(settings) is not None:
            return [("V-S1", "s1_acceptance"), ("V-S3", "s3_acceptance")]
        # One registered failure attempt per cloud, with supervised intervention.
        return [("V-S1", "s1_acceptance"), ("V-S3", "s3_acceptance"),
                ("V-A-FAIL", "aws_failure"), ("V-Z-FAIL", "azure_failure"),
                ("V-G-FAIL", "gcp_failure")]
    if stage in {"calibration", "day"}:
        return [("CAL-S1" if stage == "calibration" else "DAY", stage)]
    selected = [(f"M-S{scenario}-D{day}-{window.upper()}", f"s{scenario}")
                for day in range(1, 8) for window in WINDOWS for scenario in (1, 3)]
    if calendar_variant == ROLLING_DEC9_CALENDAR:
        selected = [(entry_id, alias) for entry_id, alias in selected
            if not any(entry_id.endswith(f"-D1-{window.upper()}") for window in WINDOWS[:2])]
        selected.extend((f"M-S{scenario}-D8-{window.upper()}", f"s{scenario}")
            for window in WINDOWS[:2] for scenario in (1, 3))
    return selected


def _allowance(settings, stage, providers, *, entry_id=None):
    stage_inputs = settings.get("stage_inputs", {}).get(stage, {})
    week_lifetime_cap = stage_inputs.get("workflow_lifetime_cap_seconds", 1200) if stage == "week" else None
    if stage == "week" and (type(week_lifetime_cap) is not int or not 1200 <= week_lifetime_cap <= 21600):
        raise ValueError("stage_inputs.week.workflow_lifetime_cap_seconds must be an integer from 1200 through 21600")
    configured_profile = stage_inputs.get("workflow_profile")
    if stage == "acceptance" and entry_id in {"V-A-FAIL", "V-Z-FAIL", "V-G-FAIL"}:
        profile = stage_inputs.get("failure_workflow_profile")
    else:
        profile = configured_profile
    if profile is not None:
        spec = profile_spec(profile)
        if spec is None or spec["stage"] != stage:
            raise ValueError(f"unsupported workflow_profile for {stage}")
        row = profile_allowance(profile, set(providers))
        supplied = stage_inputs.get("allowance")
        if supplied is not None:
            normalized = copy.deepcopy(supplied)
            normalized["provider_leads_seconds"] = {p: normalized.get("provider_leads_seconds", {}).get(p) for p in sorted(providers)}
            normalized.pop("source_id", None)
            normalized.pop("completed_stages", None)
            expected = {k: v for k, v in row.items() if k != "completed_stages"}
            def contradicts(value, wanted):
                if value is None:
                    return False
                if isinstance(value, dict) and isinstance(wanted, dict):
                    return any(key not in wanted or contradicts(item, wanted[key]) for key, item in value.items())
                return value != wanted
            if any(contradicts(value, expected.get(key)) for key, value in normalized.items()):
                raise ValueError(f"{profile} requires its complete fixed stage vector")
    else:
        try:
            row = copy.deepcopy(stage_inputs["allowance"])
        except KeyError as exc:
            raise ValueError(f"set stage_inputs.{stage}.allowance from measured setup/copy/cleanup times") from exc
    row["provider_leads_seconds"] = {p: row["provider_leads_seconds"][p] for p in providers}
    row["completed_stages"] = []
    allowance = WorkflowAllowance(**row)
    mode = {"acceptance": "acceptance", "calibration": "calibration",
            "day": "diagnostic_day", "week": "short_study"}[stage]
    if allowance.measurement_seconds < minimum_protocol_seconds(ExperimentMode(mode)) + allowance.measurement_shutdown_seconds:
        raise ValueError(f"{stage} allowance.measurement_seconds does not cover the complete protocol")
    cap = profile_spec(profile)["cap_seconds"] if profile else (
        week_lifetime_cap if stage == "week" else
        {"acceptance": 1200, "calibration": 1800, "day": 87600}[stage])
    barrier = profile_spec(profile)["barrier_seconds"] if profile else 0
    if allowance.total_seconds + barrier + max(allowance.provider_leads_seconds.values()) > cap:
        raise ValueError(f"{stage} complete workflow plus provider expiry lead exceeds registered {cap}s cap")
    if allowance.stabilization_seconds != 60:
        raise ValueError("allowance must preserve 60-second stabilization")
    return row


def _required_gate_keys(stage):
    required = {"f10_offline", "paid_authorization", "quota_review"}
    if stage != "acceptance":
        required.add("paid_acceptance")
    required |= {"acceptance": {"paired_acceptance"}, "calibration": {"calibration_authorized"},
                 "day": {"common_n", "diagnostic_day_authorized", "size_export_review"},
                 "week": {"common_n", "study_window", "weekly_concurrency", "size_export_review"}}[stage]
    return required


def _validate_rolling_dec9_calendar(plan: dict[str, Any], settings: dict[str, Any],
        study_window_approval: dict[str, Any], *, draft: bool) -> None:
    variant = plan.get("calendar_variant")
    if variant is None:
        return
    if variant != ROLLING_DEC9_CALENDAR:
        raise ValueError("unsupported campaign calendar_variant")
    inputs = settings.get("stage_inputs", {}).get("week", {})
    if (inputs.get("first_day_utc") != ROLLING_DEC9_FIRST_DAY
            or inputs.get("windows_utc") != ROLLING_DEC9_WINDOWS
            or inputs.get("workflow_lifetime_cap_seconds") != ROLLING_DEC9_LIFETIME_CAP_SECONDS):
        raise ValueError("rolling_dec9_2026_v1 requires Dec 2 UTC, 00/06/12/18 UTC bands, and the 4200-second cap")
    if not draft:
        fields = study_window_approval.get("fields", {})
        expected = {"calendar_variant": ROLLING_DEC9_CALENDAR,
            "first_day_utc": ROLLING_DEC9_FIRST_DAY,
            "last_day_utc": "2026-12-09", "windows_utc": ROLLING_DEC9_WINDOWS,
            "workflow_lifetime_cap_seconds": ROLLING_DEC9_LIFETIME_CAP_SECONDS}
        if fields != expected:
            raise ValueError("study_window approval must bind the exact rolling Dec 2-9 calendar variant")


def _week_cleanup_horizon(start: date, windows: dict[str, str], selected: list[tuple[str, str]],
        workflow_cap_seconds: int) -> datetime:
    scheduled = []
    for entry_id, _alias in selected:
        parts = entry_id.split("-")
        day = int(parts[2][1:])
        band = parts[3].lower()
        scheduled.append(_utc(f"{start + timedelta(days=day - 1)}T{windows[band]}+00:00",
            "WEEK selected final slot"))
    if not scheduled:
        raise ValueError("WEEK calendar has no scheduled entries")
    return max(scheduled) + timedelta(seconds=workflow_cap_seconds)


def _validate_week_cleanup_horizon(valid_through: datetime, start: date,
        windows: dict[str, str], selected: list[tuple[str, str]], workflow_cap_seconds: int) -> datetime:
    horizon = _week_cleanup_horizon(start, windows, selected, workflow_cap_seconds)
    if valid_through < horizon:
        raise ValueError(f"credential_refresh evidence must remain valid through stage cleanup ({horizon.isoformat()})")
    return horizon


def _generated_week_replay_quota_scope(scope_value: dict[str, Any], *,
        base_state: Path, base_results: Path, generated_state: Path,
        generated_results: Path, repository_root: Path,
        archive_sink: dict[str, Any]) -> dict[str, Any]:
    """Bind generated stage roots while retaining the distinct export base role."""
    from .replay_quota import validate_replay_quota_scope
    scope = validate_replay_quota_scope(scope_value)
    base_state, base_results = Path(base_state).absolute(), Path(base_results).absolute()
    generated_state, generated_results = Path(generated_state).absolute(), Path(generated_results).absolute()
    repository_root = Path(repository_root).absolute()
    if (generated_state.parent != base_state or generated_results.parent != base_results
            or generated_state.is_symlink() or generated_results.is_symlink()):
        raise ValueError("generated WEEK quota roots are not exact children of the reviewed base roots")
    staging = Path(archive_sink["staging_directory"]).absolute()
    restore = Path(archive_sink.get("restore_path") or staging.parent).absolute()
    scope["filesystem_paths"] = sorted({
        str(generated_state), str(generated_results), str(repository_root / "results"),
        str(Path(archive_sink["archive_root"]).absolute()), str(staging), str(restore),
        scope["mountpoint"],
    })
    return validate_replay_quota_scope(scope)


def _gate_rows(settings, stage, *, draft=False):
    declarations = {**settings.get("approvals", {}),
                    **settings.get("stage_inputs", {}).get(stage, {}).get("approvals", {})}
    required = _required_gate_keys(stage)
    if draft:
        return {key: declarations.get(key, {}) for key in required}
    for key in sorted(required):
        row = declarations.get(key)
        if not isinstance(row, dict) or row.get("confirmed") is not True:
            raise ValueError(f"explicitly confirm {key} against real source evidence in operator settings")
        _path(row.get("source"), f"approvals.{key}.source", file=True)
        if not isinstance(row.get("fields", {}), dict):
            raise ValueError(f"approvals.{key}.fields must be a map")
    return {key: declarations[key] for key in required}


def _approval_paths(directory: Path, stage: str) -> dict[str, str]:
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    directory.chmod(0o700)
    return {key: str(directory / f"{key}.json") for key in sorted(_required_gate_keys(stage))}


def _azure_auxiliary_owner(entry_id: str, child: Any, deployment: Any, subscription_id: str) -> dict[str, Any]:
    from .azure_provider import _slug

    slug = _slug(deployment)
    group = f"/subscriptions/{subscription_id}/resourceGroups/{slug}"
    return {"entry_id": entry_id, "run_id": child.run_id, "campaign_id": child.campaign_id,
        "deployment_id": child.deployment_id, "config_sha256": child.config_provenance.sha256,
        "resource_group_id": group,
        "vm_ids": [f"{group}/providers/Microsoft.Compute/virtualMachines/{slug}-{role}" for role in ("a", "b")],
        "nic_ids": [f"{group}/providers/Microsoft.Network/networkInterfaces/{slug}-{role}-nic" for role in ("a", "b")]}


def _initialized_azure_child(reference: Any, campaign_id: str, root: Path):
    from .manifests import ChildRunManifest

    if str(getattr(reference.provider, "value", reference.provider)) != "azure":
        raise ValueError("Azure auxiliary cleanup reference must identify the Azure child")
    child_path = Path(reference.manifest_path)
    if not child_path.is_absolute():
        child_path = root / child_path
    child_path = child_path.absolute()
    if (any(part.is_symlink() for part in (child_path, *child_path.parents))
            or not child_path.is_file()):
        raise ValueError("Azure auxiliary cleanup initialized child manifest is unavailable")
    child = ChildRunManifest.model_validate_json(child_path.read_bytes())
    if (child.provider != "azure" or child.run_id != reference.run_id
            or child.campaign_id != campaign_id or child.execution_state != "initialized"
            or child.actual_started_at is not None or child.actual_finished_at is not None
            or child.commands or child.timings or child.artifact_records):
        raise ValueError("Azure auxiliary cleanup child manifest differs from the initialized parent reference")
    return child


def _profile_execution_window(inputs: dict, stage: str) -> dict[str, str]:
    window = inputs.get("execution_window_utc")
    if not isinstance(window, dict) or set(window) != {"not_before_utc", "not_after_utc"}:
        raise ValueError(f"{stage}.execution_window_utc requires not_before_utc and not_after_utc for ready-triggered validation")
    start = _utc(window["not_before_utc"], f"{stage}.execution_window_utc.not_before_utc")
    end = _utc(window["not_after_utc"], f"{stage}.execution_window_utc.not_after_utc")
    if end <= start:
        raise ValueError("validation execution window must be positive")
    return {"not_before_utc": start.isoformat(), "not_after_utc": end.isoformat()}


def _profile_dispatch_window(inputs: dict, stage: str, execution_window: dict[str, str]) -> dict[str, str]:
    """Validate a split dispatch window, preserving the historical shared-window default."""
    if "dispatch_window_utc" not in inputs:
        # Older ready-profile settings used one interval for both dispatch and
        # common measurement start. Preserve that exact, finite behavior.
        return dict(execution_window)
    window = inputs["dispatch_window_utc"]
    if not isinstance(window, dict) or set(window) != {"not_before_utc", "not_after_utc"}:
        raise ValueError(f"{stage}.dispatch_window_utc requires not_before_utc and not_after_utc for ready-triggered validation")
    start = _utc(window["not_before_utc"], f"{stage}.dispatch_window_utc.not_before_utc")
    end = _utc(window["not_after_utc"], f"{stage}.dispatch_window_utc.not_after_utc")
    common_end = _utc(execution_window["not_after_utc"], f"{stage}.execution_window_utc.not_after_utc")
    if end <= start or end > common_end:
        raise ValueError("validation dispatch window must be positive and end no later than the common measurement window")
    return {"not_before_utc": start.isoformat(), "not_after_utc": end.isoformat()}


def _ready_credential_horizon(inputs: dict, stage: str, cap_seconds: int) -> datetime:
    execution_window = _profile_execution_window(inputs, stage)
    dispatch_window = _profile_dispatch_window(inputs, stage, execution_window)
    return _utc(dispatch_window["not_after_utc"], f"{stage}.dispatch_window_utc.not_after_utc") + timedelta(seconds=cap_seconds)


def _acceptance_dispatch_policy(settings, approval_refs):
    declaration = {**settings.get("approvals", {}),
                   **settings.get("stage_inputs", {}).get("acceptance", {}).get("approvals", {})}["paired_acceptance"]
    fields = declaration.get("fields", {})
    inputs = settings.get("stage_inputs", {}).get("acceptance", {})
    ready_triggered = inputs.get("workflow_profile") == ACCEPTANCE_PROFILE
    window = _profile_execution_window(inputs, "acceptance") if ready_triggered else None
    dispatch_window = _profile_dispatch_window(inputs, "acceptance", window) if ready_triggered else None
    if (fields.get("mode") != "paired_acceptance_s1_s3" or fields.get("max_parallel_entries") != 2
            or (ready_triggered and fields.get("execution_window_utc") != window)
            or (ready_triggered and fields.get("dispatch_window_utc", window) != dispatch_window)
            or (not ready_triggered and _utc(fields.get("start_utc"), "approvals.paired_acceptance.fields.start_utc").isoformat()
                != _utc(inputs.get("start_utc"), "stage_inputs.acceptance.start_utc").isoformat())):
        raise ValueError("paired_acceptance must bind the pair and exact approved validation timing policy")
    evidence_path = _path(approval_refs["paired_acceptance"], "paired_acceptance evidence", file=True)
    if ready_triggered:
        return {"policy_id": "acceptance-paired-s1-s3-ready-v1", "group_by": "acceptance_slot",
            "scenarios": ["S1", "S3"], "max_parallel_entries": 2,
            "start_policy": "all_ready", "execution_window": window,
            "dispatch_window_utc": dispatch_window,
            "ready_window_seconds": 600, "evidence_path": str(evidence_path), "evidence_sha256": _sha(evidence_path)}
    start_utc = _utc(inputs.get("start_utc"), "stage_inputs.acceptance.start_utc").isoformat()
    return {"policy_id": "acceptance-paired-s1-s3-v1", "group_by": "acceptance_slot",
        "scenarios": ["S1", "S3"], "max_parallel_entries": 2, "start_utc": start_utc,
        "evidence_path": str(evidence_path), "evidence_sha256": _sha(evidence_path)}


def _weekly_dispatch_policy(settings, approval_refs):
    """Freeze the only supported parallel WEEK group to the reviewed S1/S3 pair."""
    declaration = {**settings.get("approvals", {}),
                   **settings.get("stage_inputs", {}).get("week", {}).get("approvals", {})}["weekly_concurrency"]
    _validate_weekly_concurrency(declaration)
    evidence_path = _path(approval_refs["weekly_concurrency"], "weekly_concurrency evidence", file=True)
    return {"policy_id": "weekly-paired-s1-s3-v1", "group_by": "launch_at",
        "scenarios": ["S1", "S3"], "priorities": ["P0", "P1"],
        "max_parallel_entries": 2, "evidence_path": str(evidence_path),
        "evidence_sha256": _sha(evidence_path)}


def _validate_weekly_concurrency(declaration):
    fields = declaration.get("fields", {})
    if fields.get("mode") != "paired_s1_s3" or fields.get("max_parallel_entries") != 2:
        raise ValueError("weekly_concurrency must explicitly admit paired_s1_s3 with max_parallel_entries: 2")


def _common_n(settings):
    path = _path(settings.get("common_n_recommendation"), "common_n_recommendation", file=True)
    recommendation = json.loads(path.read_text())
    # Recommendation is produced on the laptop. The runner only checks its
    # frozen identity; it does not analyse measurements or select a workload.
    if not isinstance(recommendation, dict) or recommendation.get("status") != "recommended":
        raise ValueError("common_n_recommendation requires locally saved recommend-common-n --format json output")
    frozen = {"state": "frozen", "common_n": recommendation.get("common_n", {}).get("value"),
        "source_campaign_id": recommendation.get("source_campaign_id", {}).get("value"),
        "source_sha256": recommendation.get("source_sha256", {}).get("value"),
        "plateau_found": recommendation.get("plateau_found", {}).get("value")}
    if len(set(recommendation.get("source_run_ids", []))) != 3:
        raise ValueError("local common-N recommendation must identify all three saved calibration runs")
    from .contracts.campaign import CommonNState
    return CommonNState.model_validate(frozen).model_dump(mode="json")


def validate_stage_inputs(plan: dict, settings: dict, root: Path, *, local_preparation: bool = False,
                          draft: bool = False) -> list[str]:
    """Read-only preflight; an empty list is local readiness, not cloud acceptance."""
    errors = []
    try:
        entries = _selected(plan, settings)
        stage = plan["stage"]
        archive_sink = settings.get("archive_sink")
        if archive_sink is not None:
            from .gcs_archive import valid_bucket_name
            archive_sink_allowed = {"bucket", "maximum_staging_bytes", "maximum_archive_bytes",
                "minimum_controller_free_bytes", "minimum_guest_free_bytes", "maximum_capsule_bytes",
                "controller_quota_free_bytes", "controller_quota_evidence_path",
                "controller_quota_evidence_sha256", "restore_path", "archive_root", "staging_directory",
                "source_credentials_file", "expected_source_principal", "expected_project_id",
                "expected_service_account_email", "replay_quota_refresh"}
            if (not isinstance(archive_sink, dict)
                    or not {"bucket", "maximum_staging_bytes", "maximum_archive_bytes",
                        "minimum_controller_free_bytes", "minimum_guest_free_bytes", "maximum_capsule_bytes",
                        "controller_quota_free_bytes", "controller_quota_evidence_path",
                        "controller_quota_evidence_sha256", "archive_root", "staging_directory",
                        "source_credentials_file", "expected_source_principal", "expected_project_id",
                        "expected_service_account_email"}.issubset(archive_sink)
                    or set(archive_sink) - archive_sink_allowed
                    or not valid_bucket_name(archive_sink.get("bucket"))
                    or type(archive_sink.get("maximum_staging_bytes")) is not int
                    or archive_sink["maximum_staging_bytes"] <= 0
                    or type(archive_sink.get("maximum_archive_bytes")) is not int
                    or archive_sink["maximum_archive_bytes"] <= 0
                    or type(archive_sink.get("minimum_controller_free_bytes")) is not int
                    or archive_sink["minimum_controller_free_bytes"] < 0
                    or type(archive_sink.get("minimum_guest_free_bytes")) is not int
                    or archive_sink["minimum_guest_free_bytes"] < 0
                    or type(archive_sink.get("maximum_capsule_bytes")) is not int
                    or archive_sink["maximum_capsule_bytes"] <= 0
                    or type(archive_sink.get("controller_quota_free_bytes")) is not int
                    or archive_sink["controller_quota_free_bytes"] < 0):
                raise ValueError("archive_sink requires measured guest/controller bounds and capsule state maximum")
            if "replay_quota_refresh" in archive_sink:
                if stage != "week":
                    raise ValueError("replay_quota_refresh is an explicit WEEK-only runtime opt-in")
                from .replay_quota import validate_replay_quota_scope
                quota_scope = validate_replay_quota_scope(archive_sink["replay_quota_refresh"])
                expected_quota_paths = {
                    str(Path(settings["state_root"]).absolute()),
                    str(Path(settings["results_root"]).absolute()),
                    str((Path(root) / "results").absolute()),
                    str(Path(archive_sink["archive_root"]).absolute()),
                    str(Path(archive_sink["staging_directory"]).absolute()),
                    str(Path(archive_sink.get("restore_path") or
                        Path(archive_sink["staging_directory"]).parent).absolute()),
                    quota_scope["mountpoint"],
                }
                if set(quota_scope["filesystem_paths"]) != expected_quota_paths:
                    raise ValueError("replay_quota_refresh filesystem_paths must exactly bind state, results, replay exports, archive, staging, restore, and the pinned mountpoint")
            from .gcs_archive import valid_archive_identity, valid_archive_source
            if (not valid_archive_source(archive_sink.get("expected_source_principal"))
                    or not valid_archive_identity(archive_sink.get("expected_project_id"),
                        archive_sink.get("expected_service_account_email"))):
                raise ValueError("archive_sink source ADC and approved archive account identity must be explicit")
            _path(archive_sink["source_credentials_file"], "archive_sink.source_credentials_file")
            _path(archive_sink["controller_quota_evidence_path"], "archive_sink.controller_quota_evidence_path", file=True)
            from .storage_admission import validate_controller_quota_evidence
            validate_controller_quota_evidence(archive_sink["controller_quota_free_bytes"],
                archive_sink["controller_quota_evidence_path"], archive_sink["controller_quota_evidence_sha256"])
            if "restore_path" in archive_sink:
                _path(archive_sink["restore_path"], "archive_sink.restore_path")
            for field in ("archive_root", "staging_directory"):
                candidate = Path(archive_sink[field])
                for base_name in ("results_root", "state_root"):
                    base = Path(settings[base_name])
                    if candidate == base or candidate in base.parents or base in candidate.parents:
                        raise ValueError(f"archive_sink.{field} must not overlap {base_name}")
            _path(archive_sink["archive_root"], "archive_sink.archive_root")
            _path(archive_sink["staging_directory"], "archive_sink.staging_directory")
            for label in ("archive_root", "staging_directory"):
                candidate = Path(archive_sink[label])
                for base_name in ("results_root", "state_root"):
                    base = Path(settings[base_name])
                    if candidate == base or candidate in base.parents or base in candidate.parents:
                        raise ValueError(f"archive_sink.{label} must not overlap {base_name}")
        _path(settings.get("state_root"), "state_root")
        _path(settings.get("results_root"), "results_root")
        if Path(settings["state_root"]) == Path(settings["results_root"]):
            raise ValueError("state_root and results_root must be separate")
        for ancestor, other in ((Path(settings["state_root"]), Path(settings["results_root"])),
                                (Path(settings["results_root"]), Path(settings["state_root"]))):
            if ancestor in other.parents:
                raise ValueError("private state and exportable results cannot contain one another")
        if sys.version_info < (3, 12):
            raise ValueError("deploy the campaign driver with Python 3.12 or newer")
        gates = _gate_rows(settings, stage, draft=draft)
        from .failure_waiver import source_waiver
        acceptance_waived = stage == "acceptance" and source_waiver(settings) is not None
        if (stage == "acceptance"
                and settings.get("stage_inputs", {}).get(stage, {}).get("workflow_profile") == ACCEPTANCE_PROFILE
                and not acceptance_waived
                and settings.get("stage_inputs", {}).get(stage, {}).get("failure_workflow_profile") != FAILURE_PROFILE):
            raise ValueError("the paired acceptance profile requires its separate finite registered-failure profile")
        if stage == "week":
            _validate_weekly_concurrency(gates["weekly_concurrency"])
            _validate_rolling_dec9_calendar(plan, settings, gates["study_window"], draft=draft)
        elif stage == "acceptance" and not draft:
            declaration = gates.get("paired_acceptance")
            if declaration is not None and "acceptance" in settings.get("stage_inputs", {}):
                fields = declaration.get("fields", {})
                inputs = settings["stage_inputs"][stage]
                if inputs.get("workflow_profile") == ACCEPTANCE_PROFILE:
                    window = _profile_execution_window(inputs, "acceptance")
                    dispatch_window = _profile_dispatch_window(inputs, "acceptance", window)
                    if (fields.get("mode") != "paired_acceptance_s1_s3" or fields.get("max_parallel_entries") != 2
                            or fields.get("execution_window_utc") != window
                            or fields.get("dispatch_window_utc", window) != dispatch_window):
                        raise ValueError("paired_acceptance must bind both exact ready-triggered validation windows")
                else:
                    start = _utc(inputs.get("start_utc"), "stage_inputs.acceptance.start_utc")
                    if (fields.get("mode") != "paired_acceptance_s1_s3" or fields.get("max_parallel_entries") != 2
                            or _utc(fields.get("start_utc"), "approvals.paired_acceptance.fields.start_utc") != start):
                        raise ValueError("paired_acceptance must bind paired_acceptance_s1_s3, two entries and the exact fixed UTC start")
        _cost_payload(settings, root, stage=stage, draft=draft)
        if stage in {"day", "week"}:
            _common_n(settings)
        if stage == "week":
            start = date.fromisoformat(str(settings["stage_inputs"][stage]["first_day_utc"]))
            windows = settings["stage_inputs"][stage]["windows_utc"]
            if set(windows) != set(WINDOWS) or len(set(windows.values())) != 4:
                raise ValueError("WEEK needs four distinct reviewed UTC windows after DAY analysis")
            for window, time in windows.items():
                _utc(f"{start}T{time}+00:00", f"windows_utc.{window}")
        elif stage == "calibration" and settings.get("stage_inputs", {}).get(stage, {}).get("workflow_profile") == CALIBRATION_PROFILE:
            inputs = settings["stage_inputs"][stage]
            window = _profile_execution_window(inputs, "calibration")
            dispatch_window = _profile_dispatch_window(inputs, "calibration", window)
            fields = gates["calibration_authorized"].get("fields", {})
            if not draft and "dispatch_window_utc" in inputs and (
                    fields.get("execution_window_utc") != window
                    or fields.get("dispatch_window_utc") != dispatch_window):
                raise ValueError("calibration_authorized must bind both exact ready-triggered validation windows")
        elif stage != "acceptance":
            _utc(settings["stage_inputs"][stage].get("start_utc"), f"stage_inputs.{stage}.start_utc")
        elif entries and settings.get("stage_inputs", {}).get(stage, {}).get("workflow_profile") != ACCEPTANCE_PROFILE:
            _utc(settings["stage_inputs"][stage].get("start_utc"), "stage_inputs.acceptance.start_utc")
        for entry_id, alias in entries:
            path = root / plan.get("configs", {}).get(alias, CONFIGS[alias])
            data = yaml.safe_load(path.read_text())
            providers = data["selected_providers"]
            _allowance(settings, stage, providers, entry_id=entry_id)
            for provider in providers:
                options = settings["providers"][provider]
                for name in ("authentication_reference", "public_key_path" if provider != "azure" else "ssh_public_key_path"):
                    _path(options.get(name), f"providers.{provider}.{name}", file=True)
                if not options.get("controller_cidr"):
                    raise ValueError(f"set providers.{provider}.controller_cidr to runner public IPv4 /32")
                network = ipaddress.ip_network(options["controller_cidr"], strict=True)
                if network.version != 4 or network.prefixlen != 32:
                    raise ValueError(f"providers.{provider}.controller_cidr must be runner IPv4 /32")
                required = {"aws": ("account_id", "ami_ids"), "azure": ("subscription_id", "tenant_id", "selected_image"),
                            "gcp": ("project_id", "images")}[provider]
                for name in required:
                    if not options.get(name):
                        raise ValueError(f"set real providers.{provider}.{name}")
                interfaces = options.get("diagnostic_interfaces")
                if (not isinstance(interfaces, dict) or set(interfaces) != {"vm_a", "vm_b"}
                    or any(not isinstance(name, str) or not name for name in interfaces.values())):
                    raise ValueError(f"set providers.{provider}.diagnostic_interfaces.vm_a/vm_b from actual image interface names")
                public_key = Path(options["public_key_path" if provider != "azure" else "ssh_public_key_path"]).read_text().strip()
                from .providers.aws import AwsRuntimeSettings
                AwsRuntimeSettings.public_key_only(public_key)
                if provider == "aws":
                    if not re.fullmatch(r"[0-9]{12}", str(options["account_id"])) or not all(
                        isinstance(image, str) and re.fullmatch(r"ami-[a-f0-9]{8,17}", image) for image in options["ami_ids"].values()):
                        raise ValueError("set actual AWS account ID and concrete regional Ubuntu AMI IDs")
                elif provider == "azure":
                    from .azure_provider import AzureRuntimeOptions
                    uuid.UUID(options["subscription_id"])
                    uuid.UUID(options["tenant_id"])
                    AzureRuntimeOptions.concrete_ubuntu_image(options["selected_image"])
                elif provider == "gcp":
                    from .providers.gcp import validate_ubuntu_image_identities
                    selected_regions = set(data["provider_configs"]["gcp"]["regions"].values())
                    validate_ubuntu_image_identities(options["images"], selected_regions=selected_regions)
        # Credential refresh is a reviewed operator fact, never inferred from a login.
        refresh = settings.get("credential_refresh", {})
        if not refresh.get("confirmed") or not refresh.get("valid_through_utc"):
            raise ValueError("record tested cloud-supported credential_refresh and valid_through_utc")
        _path(refresh.get("source"), "credential_refresh.source", file=True)
        valid_through = _utc(refresh["valid_through_utc"], "credential_refresh.valid_through_utc")
        now = datetime.now(timezone.utc)
        selected_profiles = [settings.get("stage_inputs", {}).get(stage, {}).get("workflow_profile")]
        if stage == "acceptance":
            selected_profiles.append(settings.get("stage_inputs", {}).get(stage, {}).get("failure_workflow_profile"))
        selected_caps = [profile_spec(profile)["cap_seconds"] for profile in selected_profiles if profile is not None]
        week_cap = settings.get("stage_inputs", {}).get("week", {}).get("workflow_lifetime_cap_seconds", 1200)
        if stage == "week" and (type(week_cap) is not int or not 1200 <= week_cap <= 21600):
            raise ValueError("stage_inputs.week.workflow_lifetime_cap_seconds must be an integer from 1200 through 21600")
        stage_horizon = max(selected_caps) if selected_caps else (
            week_cap if stage == "week" else {"acceptance": 6000, "calibration": 1800, "day": 87600}[stage])
        horizon = now + timedelta(seconds=stage_horizon)
        if stage == "week":
            horizon = _week_cleanup_horizon(start, windows, entries, week_cap)
        elif stage in {"acceptance", "calibration"} and selected_caps:
            horizon = _ready_credential_horizon(settings["stage_inputs"][stage], stage, stage_horizon)
        elif stage in {"calibration", "day"}:
            horizon = _utc(settings["stage_inputs"][stage]["start_utc"], "start_utc") + timedelta(seconds=stage_horizon if selected_caps else 1800 if stage == "calibration" else 87600)
        if valid_through < horizon:
            raise ValueError(f"credential_refresh evidence must remain valid through stage cleanup ({horizon.isoformat()})")
        missing_tools = [name for name in ("terraform", "aws", "az", "gcloud", "ssh", "scp") if shutil.which(name) is None]
        if missing_tools:
            raise ValueError("install required controller tools on Linux: " + ", ".join(missing_tools))
        prebuilt_bundle = settings.get("prebuilt_bundle")
        if prebuilt_bundle is not None:
            if not isinstance(prebuilt_bundle, dict) or set(prebuilt_bundle) != {"path", "sha256"}:
                raise ValueError("prebuilt_bundle requires exactly the reviewed local path and SHA-256")
            from .bootstrap import BootstrapConfig
            try:
                BootstrapConfig.model_validate({**_bootstrap(prebuilt_bundle),
                    "install_prefix": "/var/lib/cnb/install"})
            except (TypeError, ValueError) as exc:
                raise ValueError("prebuilt_bundle path, digest or production source pins are invalid") from exc
            timeouts = settings.get("timeouts", {})
            _validate_prebuilt_bundle_timeouts(timeouts)
        minimum = settings.get("minimum_free_bytes")
        if type(minimum) is not int or minimum <= 0:
            raise ValueError("set positive minimum_free_bytes from measured stage storage needs")
        review = (_gate_rows(settings, stage, draft=draft)["size_export_review"].get("fields", {})
                  if stage in {"day", "week"} and archive_sink is not None else {})
        if stage in {"day", "week"} and not draft:
            review = _gate_rows(settings, stage)["size_export_review"].get("fields", {})
            remote_archive = archive_sink is not None
            if remote_archive and review.get("capsule_state_manifest_bytes", 0) < archive_sink["maximum_capsule_bytes"]:
                raise ValueError("storage review capsule state bound is below archive_sink.maximum_capsule_bytes")
            if remote_archive and (review.get("controller_quota_free_bytes") != archive_sink["controller_quota_free_bytes"]
                    or review.get("controller_quota_evidence_sha256") != archive_sink["controller_quota_evidence_sha256"]
                    or review.get("controller_quota_evidence_path") != archive_sink["controller_quota_evidence_path"]):
                raise ValueError("storage review controller quota does not match the archive sink evidence")
            validate_storage_review(stage, review, minimum_free_bytes=minimum,
                                    results_path=Path(settings["results_root"]),
                                    storage_mode="remote_archive" if remote_archive else "local",
                                    workflow_profile=settings.get("stage_inputs", {}).get(stage, {}).get("workflow_profile"))
        disk_path = Path(settings["results_root"])
        while not disk_path.exists():
            disk_path = disk_path.parent
        storage_floor = (review.get("expected_concurrent_archive_part_count", 1)
            * review.get("maximum_archive_part_bytes", 0)
            + review.get("capsule_state_manifest_bytes", 0)
            + review.get("controller_reserve_bytes", 0)) if stage in {"day", "week"} and archive_sink is not None else minimum
        if (stage == "week" and isinstance(archive_sink, dict)
                and "replay_quota_refresh" in archive_sink
                and archive_sink["replay_quota_refresh"].get("minimum_available_bytes") != storage_floor):
            raise ValueError("replay_quota_refresh minimum_available_bytes must equal the frozen WEEK storage-review controller floor")
        observed_storage_free = (archive_sink["controller_quota_free_bytes"]
            if stage in {"day", "week"} and archive_sink is not None
            else shutil.disk_usage(disk_path).free)
        if observed_storage_free < storage_floor:
            raise ValueError("measured destination quota or free space is below the declared stage requirement")
        # Check the installed bounded transport before read-only identity APIs.
        # Source-bound amounts and approval still fail closed at admission.
        if not local_preparation:
            from .financial_controls import require_transfer_capability
            require_transfer_capability()
            errors.extend(check_provider_identities(settings["providers"]))
    except (ValueError, KeyError, OSError, TypeError) as exc:
        errors.append(str(exc) if not isinstance(exc, KeyError) else f"missing operator setting: {exc.args[0]}")
    return errors


def _validate_prebuilt_bundle_timeouts(timeouts: dict) -> None:
    """Keep the ordinary command limit, with one explicit longer prep option."""
    if (timeouts.get("command_seconds", 90) not in (90, 300)
            or timeouts.get("transfer_seconds", 45) != 45):
        raise ValueError("prebuilt bundle profile must use a 90s or 300s command limit and preserve the accepted 45s transfer limit")


_EUR_RESERVE_RELEASE_REQUEST = {"status": "pending", "currency": "EUR", "release_eur": "14"}
_EUR15_RESERVE_RELEASE_REQUEST = {"status": "pending", "currency": "EUR",
    "prior_release_eur": "14", "additional_release_eur": "15", "cumulative_release_eur": "29"}
_O2_RESERVE_RELEASE_REQUEST = {"status": "pending", "currency": "EUR",
    "prior_release_eur": "37", "additional_release_eur": "13", "cumulative_release_eur": "50"}
_EUR14_AUTHORITY_SHA256 = "97deee1289455535dad654b6618ebd6f32e562175d55da4f5b4bfd612d0e0aa6"
_EUR29_AUTHORITY_SHA256 = "f12175ff678980460894e91d489d9d408c95d6b644dc4dd5395cd4006d3552d0"


def _cumulative_reserve_release_request(request: dict[str, Any]) -> tuple[Decimal, dict[str, str]] | None:
    """Recognize a positive additional release against the pinned EUR 29 history."""
    if (set(request) != {"status", "currency", "prior_release_eur", "additional_release_eur",
            "cumulative_release_eur"} or request.get("status") != "pending"
            or request.get("currency") != "EUR" or request.get("prior_release_eur") != "29"):
        return None
    try:
        additional = Decimal(request["additional_release_eur"])
        cumulative = Decimal(request["cumulative_release_eur"])
    except (InvalidOperation, TypeError, ValueError):
        return None
    if (not additional.is_finite() or not cumulative.is_finite()
            or additional <= 0 or additional > 21 or cumulative != 29 + additional
            or additional != additional.quantize(Decimal("0.01"))
            or str(additional) != request["additional_release_eur"]
            or str(cumulative) != request["cumulative_release_eur"]):
        return None
    return additional, dict(request)


def _reserve_release_policy(settings, stage: str | None, *, draft: bool,
                            now: datetime) -> tuple[dict[str, str] | None, dict[str, Any] | None]:
    """Return non-authorizing draft metadata and, only after approval, the source-bound guard snapshot."""
    pricing = settings.get("pricing", {})
    request = pricing.get("pending_eur_reserve_release")
    continuation_ref = pricing.get("continuation_authorization")
    guard_correction_ref = pricing.get("legacy_usd_guard_correction")
    exposure_amendment_ref = pricing.get("continuation_exposure_amendment")
    resume_source_ref = pricing.get("continuation_resume_source")
    budget_amendment_ref = pricing.get("continuation_budget_amendment")
    timing_proposal_ref = pricing.get("continuation_timing_proposal")
    ceiling_amendment_ref = pricing.get("continuation_ceiling_amendment")
    total_ceiling_amendment_ref = pricing.get("continuation_total_ceiling_amendment")
    working_allocation_amendment_ref = pricing.get("continuation_working_allocation_amendment")
    cal_total_ceiling_ref = pricing.get("cal_total_ceiling_amendment")
    cal_ceiling_ref = pricing.get("cal_ceiling_amendment")
    cal_prior_ref = pricing.get("cal_prior_budget_amendment")
    day_financial_sources = pricing.get("day_financial_sources")
    if day_financial_sources is not None:
        if (stage != "day" or request is not None
                or settings.get("stage_inputs", {}).get("day", {}).get("workflow_profile") not in DAY_PROFILES
                or settings.get("pricing", {}).get("workflow_profiles") != [settings.get("stage_inputs", {}).get("day", {}).get("workflow_profile")]
                or any(value is not None for value in (continuation_ref, guard_correction_ref,
                    exposure_amendment_ref, resume_source_ref, budget_amendment_ref,
                    timing_proposal_ref, ceiling_amendment_ref, total_ceiling_amendment_ref,
                    working_allocation_amendment_ref, cal_ceiling_ref, cal_prior_ref,
                    cal_total_ceiling_ref))
                or not isinstance(day_financial_sources, dict)
                or set(day_financial_sources) - {"directive", "o9_budget", "o16_ceiling",
                    "o32_ceiling", "shared_history", "numeric_agreement"}
                or not {"directive", "o9_budget", "o16_ceiling", "o32_ceiling",
                    "shared_history"} <= set(day_financial_sources)
                or (settings.get("stage_inputs", {}).get("day", {}).get("workflow_profile") == DAY_27H_PROFILE
                    and "numeric_agreement" not in day_financial_sources)
                or (settings.get("stage_inputs", {}).get("day", {}).get("workflow_profile") == DAY_26H_PROFILE
                    and "numeric_agreement" in day_financial_sources)):
            raise ValueError("DAY financial proposal requires only its exact DAY instruction, ceiling lineage and frozen history")
        from .financial_controls import (FinancialAuthorization, Source, stamp,
            _DAY_DIRECTIVE_TEXT_SHA256, _DAY_STANDING_POLICY_TEXT_SHA256,
            validate_day_ceiling_sources, validate_day_directive_source,
            validate_day_numeric_agreement_source)
        try:
            directive = validate_day_directive_source(Source.model_validate(day_financial_sources["directive"]))
            o9 = Source.model_validate(day_financial_sources["o9_budget"])
            o16 = Source.model_validate(day_financial_sources["o16_ceiling"])
            o32 = Source.model_validate(day_financial_sources["o32_ceiling"])
            validate_day_ceiling_sources(o9, o16, o32)
            profile_id = settings.get("stage_inputs", {}).get("day", {}).get("workflow_profile")
            agreement = None
            agreement_approved_at = None
            if profile_id == DAY_27H_PROFILE:
                agreement, agreement_approved_at = validate_day_numeric_agreement_source(
                    Source.model_validate(day_financial_sources["numeric_agreement"]))
            history = Source.model_validate(day_financial_sources["shared_history"])
            history_payload = history.json()
            if (history_payload.get("schema_version") != 1
                    or history_payload.get("kind") != "frozen-shared-financial-history"
                    or history_payload.get("ledger_scope_id") != settings.get("ledger", {}).get("scope_id")
                    or not isinstance(history_payload.get("reservation_sha256"), dict)
                    or not isinstance(history_payload.get("source_history"), list)):
                raise ValueError("invalid frozen shared-history source")
        except (TypeError, ValueError, OSError) as exc:
            raise ValueError("DAY financial sources are missing, changed or invalid") from exc
        proposal = {"schema_version": 1, "kind": "non-authorizing-day-financial-proposal",
            "directive": directive.model_dump(), "grant_identity_sha256": _DAY_DIRECTIVE_TEXT_SHA256,
            "standing_policy_text_sha256": _DAY_STANDING_POLICY_TEXT_SHA256,
            "o9_budget": o9.model_dump(), "o16_ceiling": o16.model_dump(),
            "o32_ceiling": o32.model_dump(), "shared_history": history.model_dump(),
            "scope_id": settings.get("ledger", {}).get("scope_id"),
            "profile_id": profile_id, "case_limit_eur": ("90" if profile_id == DAY_27H_PROFILE else "85"),
            "reserve_release_eur": "0", "funding_applied": False, "dispatch_authorized": False}
        if agreement is not None:
            proposal["numeric_agreement"] = agreement.model_dump()
            proposal["agreed_expected_case_eur"] = "34.96"
        if draft:
            return None, proposal
        try:
            declarations = {**settings.get("approvals", {}),
                **settings.get("stage_inputs", {}).get("day", {}).get("approvals", {})}
            declaration = declarations.get("paid_authorization", {})
            if declaration.get("confirmed") is not True:
                raise ValueError("frozen DAY activation requires its exact typed paid_authorization")
            card_path = _path(declaration.get("source"), "approvals.paid_authorization.source", file=True)
            expected_hash = _sha(card_path)
            if not re.fullmatch(r"[a-f0-9]{64}", expected_hash):
                raise ValueError("DAY paid_authorization source SHA-256 is invalid")
            card_source = Source(path=str(card_path), sha256=expected_hash)
            card = FinancialAuthorization.model_validate(card_source.json())
            current = now
            if (card.day_directive_source != directive or card.day_o9_budget_source != o9
                    or card.day_o16_ceiling_source != o16 or card.day_o32_ceiling_source != o32
                    or card.shared_history_snapshot != history or card.day_scope_source is None
                    or card.ledger_scope_id != settings.get("ledger", {}).get("scope_id")
                    or stamp(card.approved_at) > stamp(current)
                    or (agreement_approved_at is not None and stamp(card.approved_at) != agreement_approved_at)
                    or not stamp(card.valid_from) <= stamp(current) < stamp(card.valid_until)):
                raise ValueError("typed DAY source identity, ceiling, history or approval window differs")
        except (TypeError, ValueError, OSError) as exc:
            raise ValueError(f"DAY paid_authorization is missing, changed, stale or out of scope: {exc}") from exc
        return None, {"authority": card_source.model_dump(),
            "day_directive_source": directive.model_dump(),
            "day_scope_source": card.day_scope_source.model_dump(),
            "day_o9_budget_source": o9.model_dump(),
            "day_o16_ceiling_source": o16.model_dump(),
            "day_o32_ceiling_source": o32.model_dump(),
            **({"day_numeric_agreement_source": agreement.model_dump()} if agreement is not None else {}),
            "shared_history_snapshot": history.model_dump(), "caps": card.caps.model_dump(),
            "batch_id": card.batch_id, "stage_id": card.stage_id, "scope_id": card.ledger_scope_id,
            "day_grant_identity_sha256": _DAY_DIRECTIVE_TEXT_SHA256}
    cal_scope = pricing.get("cal_s1_scope")
    if any(value is not None for value in
            (cal_ceiling_ref, cal_prior_ref, cal_total_ceiling_ref, cal_scope)):
        if (stage != "calibration" or request is not None or cal_ceiling_ref is None
                or cal_prior_ref is None or not isinstance(cal_scope, dict)
                or cal_total_ceiling_ref is None
                or set(cal_scope) != {"batch_id", "scope_id"}
                or any(not isinstance(cal_scope.get(key), str) or not cal_scope[key].strip()
                       for key in ("batch_id", "scope_id"))
                or cal_scope["scope_id"] != settings.get("ledger", {}).get("scope_id")):
            raise ValueError("CAL-S1 financing requires its exact one-stage shared-scope proposal and no reserve-release request")
        if (continuation_ref is not None or guard_correction_ref is not None
                or exposure_amendment_ref is not None or resume_source_ref is not None
                or budget_amendment_ref is not None or timing_proposal_ref is not None
                or ceiling_amendment_ref is not None):
            raise ValueError("CAL-S1 authority cannot be combined with O-series acceptance continuation authority")
        from .financial_controls import (FinancialAuthorization, Source, stamp,
            validate_o9_budget_amendment_source, validate_o16_ceiling_amendment_source,
            validate_o32_total_ceiling_amendment_source, _validate_cal_approval)
        try:
            cal_ceiling = Source.model_validate(cal_ceiling_ref)
            cal_prior = Source.model_validate(cal_prior_ref)
            cal_total_ceiling = Source.model_validate(cal_total_ceiling_ref)
            if cal_prior.sha256 != "ef76e9f7d1ee5473e69dd37b2d04ab163e519da8a6d4473dcc7d549a96866305":
                raise ValueError("CAL-S1 proposal must cite the exact O9 lineage for O16")
            validate_o9_budget_amendment_source(cal_prior)
            validate_o16_ceiling_amendment_source(cal_ceiling, prior_budget_amendment=cal_prior)
            validate_o32_total_ceiling_amendment_source(cal_total_ceiling,
                prior_budget_amendment=cal_prior, prior_ceiling_amendment=cal_ceiling)
        except (TypeError, ValueError) as exc:
            raise ValueError("CAL-S1 proposal has a missing, changed or invalid O16/O9 ceiling source") from exc
        proposal = {"kind": "non-authorizing-cal-s1-cost-proposal",
            "cal_ceiling_amendment": cal_ceiling.model_dump(),
            "cal_prior_budget_amendment": cal_prior.model_dump(),
            "continuation_total_ceiling_amendment": cal_total_ceiling.model_dump(),
            "scope_id": cal_scope["scope_id"], "batch_id": cal_scope["batch_id"],
            "stage_id": settings.get("_cal_frozen_stage_id"), "reserve_release_eur": "0"}
        if draft:
            return None, proposal
        declaration = settings.get("approvals", {}).get("paid_authorization", {})
        if declaration.get("confirmed") is not True:
            raise ValueError("frozen CAL-S1 activation requires its separate exact paid_authorization")
        card_path = _path(declaration.get("source"), "approvals.paid_authorization.source", file=True)
        expected_hash = declaration.get("sha256")
        if (not isinstance(expected_hash, str) or not re.fullmatch(r"[a-f0-9]{64}", expected_hash)
                or _sha(card_path) != expected_hash):
            raise ValueError("CAL-S1 paid_authorization requires its exact declared source SHA-256")
        source = Source(path=str(card_path), sha256=expected_hash)
        try:
            card = FinancialAuthorization.model_validate(source.json())
            current = stamp(now)
            if (card.cal_ceiling_amendment != cal_ceiling
                    or card.cal_prior_budget_amendment != cal_prior
                    or card.continuation_total_ceiling_amendment != cal_total_ceiling
                    or card.ledger_scope_id != cal_scope["scope_id"]
                    or card.batch_id != cal_scope["batch_id"]
                    or (settings.get("_cal_frozen_stage_id") is not None
                        and card.stage_id != settings.get("_cal_frozen_stage_id"))
                    or stamp(card.approved_at) > current
                    or not stamp(card.valid_from) <= current < stamp(card.valid_until)):
                raise ValueError("CAL-S1 card identity, source chain or approval window differs from its proposal")
            replacement = card.cal_replacement_decision
            if replacement is not None:
                cal_entries = [row for row in card.entries
                    if row.get("mode") == "calibration"
                    and row.get("config_id") == "exp-001-calibration"]
                if len(cal_entries) != 1:
                    raise ValueError("CAL replacement card must identify exactly one fixed-batch CAL-S1 entry")
                cal_binding = cal_entries[0]
            else:
                cal_binding = card.entries[0]
            _validate_cal_approval(card, cal_binding, now=current, end=current)
        except (TypeError, ValueError, IndexError) as exc:
            raise ValueError(f"CAL-S1 paid_authorization is missing, changed, stale or out of scope: {exc}") from exc
        paid = {"authority": source.model_dump(),
            **({"cal_replacement_decision": card.cal_replacement_decision.model_dump(mode="json")}
               if card.cal_replacement_decision is not None
               else {"cal_approval": card.cal_approval.model_dump()}),
            "cal_ceiling_amendment": cal_ceiling.model_dump(),
            "cal_prior_budget_amendment": cal_prior.model_dump(),
            "continuation_total_ceiling_amendment": cal_total_ceiling.model_dump(),
            "caps": card.caps.model_dump(), "batch_id": card.batch_id,
            "stage_id": card.stage_id, "scope_id": card.ledger_scope_id}
        return None, paid
    if request is None:
        if (continuation_ref is None and guard_correction_ref is None
                and exposure_amendment_ref is None and budget_amendment_ref is None
                and timing_proposal_ref is None and resume_source_ref is None
                and ceiling_amendment_ref is None and total_ceiling_amendment_ref is None
                and working_allocation_amendment_ref is None):
            return None, None
        if continuation_ref is None or guard_correction_ref is None:
            raise ValueError("the S1/S3 USD guard correction requires both exact source-bound approvals")
        if stage != "acceptance":
            raise ValueError("the source-bound S1/S3 continuation is limited to normal acceptance pricing")
        from .financial_controls import (FinancialAuthorization, Source,
            _validate_o2_amendment, stamp, validate_o3_continuation_source,
            validate_o3_legacy_usd_guard_source, validate_o4_retry_cap_removal_source,
            validate_o9_budget_amendment_source, validate_continuation_timing_proposal_source,
            validate_o9_resume_source, validate_o16_ceiling_amendment_source)
        try:
            continuation = Source.model_validate(continuation_ref)
            correction = Source.model_validate(guard_correction_ref)
            exposure_amendment = (Source.model_validate(exposure_amendment_ref)
                if exposure_amendment_ref is not None else None)
            budget_amendment = (Source.model_validate(budget_amendment_ref)
                if budget_amendment_ref is not None else None)
            timing_proposal = (Source.model_validate(timing_proposal_ref)
                if timing_proposal_ref is not None else None)
            resume_source = (Source.model_validate(resume_source_ref)
                if resume_source_ref is not None else None)
            ceiling_amendment = (Source.model_validate(ceiling_amendment_ref)
                if ceiling_amendment_ref is not None else None)
            total_ceiling_amendment = (Source.model_validate(total_ceiling_amendment_ref)
                if total_ceiling_amendment_ref is not None else None)
            working_allocation_amendment = (Source.model_validate(working_allocation_amendment_ref)
                if working_allocation_amendment_ref is not None else None)
            price_path = pricing.get('fresh_readback_path') or pricing.get('source')
            price_sha = pricing.get('fresh_readback_sha256')
            if price_sha is None and isinstance(price_path, str) and Path(price_path).is_file():
                price_sha = _sha(Path(price_path))
            price_source = (Source(path=str(price_path), sha256=price_sha)
                if isinstance(price_path, str) and isinstance(price_sha, str) else None)
            validate_o3_continuation_source(continuation, now=now, end=now,
                resume_source=resume_source, budget_amendment=budget_amendment,
                timing_proposal=timing_proposal, ceiling_amendment=ceiling_amendment,
                retry_scope=exposure_amendment, price_source=price_source)
            validate_o3_legacy_usd_guard_source(correction)
            if exposure_amendment is not None:
                validate_o4_retry_cap_removal_source(exposure_amendment)
            o9_sources = (resume_source, budget_amendment, timing_proposal)
            if any(value is None for value in o9_sources) != all(value is None for value in o9_sources):
                raise ValueError("O9 resume, budget and timing sources must be supplied together")
            if budget_amendment is not None and resume_source is not None:
                if exposure_amendment is None:
                    raise ValueError("O9 continuation also requires the preserved exact O4 exposure source")
                validate_o9_resume_source(resume_source)
                validate_o9_budget_amendment_source(budget_amendment)
                timing_start, timing_dispatch_end, timing_execution_end = validate_continuation_timing_proposal_source(
                    timing_proposal, budget_amendment=budget_amendment,
                    resume_source=resume_source, ceiling_amendment=ceiling_amendment,
                    retry_scope=exposure_amendment, price_source=price_source,
                    now=now, end=now)
                if timing_proposal.sha256 != '8106e4df9f07e62e0fa25d09e0c7062660c36bd327b49cd6f54b713e99b9ad77':
                    acceptance = settings.get('stage_inputs', {}).get('acceptance', {})
                    execution = _profile_execution_window(acceptance, 'acceptance')
                    dispatch = _profile_dispatch_window(acceptance, 'acceptance', execution)
                    as_utc = lambda value: stamp(_utc(value, 'O21 acceptance window'))
                    if ((as_utc(execution['not_before_utc']), as_utc(execution['not_after_utc']))
                            != (timing_start, timing_execution_end)
                            or (as_utc(dispatch['not_before_utc']), as_utc(dispatch['not_after_utc']))
                            != (timing_start, timing_dispatch_end)):
                        raise ValueError('acceptance execution/dispatch windows differ from the exact O21 timing Source')
            if ceiling_amendment is not None:
                if budget_amendment is None:
                    raise ValueError("O16 total-ceiling source requires the preserved exact O9 budget source")
                validate_o16_ceiling_amendment_source(ceiling_amendment,
                    prior_budget_amendment=budget_amendment)
            if total_ceiling_amendment is not None:
                from .financial_controls import validate_o32_total_ceiling_amendment_source
                if budget_amendment is None or ceiling_amendment is None:
                    raise ValueError("O32 total-ceiling source requires the preserved exact O9 and O16 sources")
                validate_o32_total_ceiling_amendment_source(total_ceiling_amendment,
                    prior_budget_amendment=budget_amendment,
                    prior_ceiling_amendment=ceiling_amendment)
            if working_allocation_amendment is not None:
                from .financial_controls import validate_continuation_working_allocation_source
                if (total_ceiling_amendment is None or budget_amendment is None
                        or ceiling_amendment is None):
                    raise ValueError("standing working-allocation source requires the preserved O9/O16/O32 source chain")
                validate_continuation_working_allocation_source(working_allocation_amendment,
                    total_ceiling_amendment=total_ceiling_amendment,
                    prior_budget_amendment=budget_amendment,
                    prior_ceiling_amendment=ceiling_amendment)
        except (TypeError, ValueError) as exc:
            raise ValueError("pricing S1/S3 guard sources do not match the exact approved continuation and correction") from exc
        scope_id = settings.get("ledger", {}).get("scope_id")
        if not isinstance(scope_id, str) or not scope_id.strip():
            raise ValueError("the S1/S3 continuation pricing source requires the existing shared ledger scope")
        planning_snapshot = {"continuation_authorization": continuation.model_dump(),
            "legacy_usd_guard_correction": correction.model_dump(), "scope_id": scope_id}
        if exposure_amendment is not None:
            planning_snapshot["continuation_exposure_amendment"] = exposure_amendment.model_dump()
        if budget_amendment is not None:
            planning_snapshot["continuation_budget_amendment"] = budget_amendment.model_dump()
            planning_snapshot["continuation_timing_proposal"] = timing_proposal.model_dump()
            planning_snapshot["continuation_resume_source"] = resume_source.model_dump()
        if ceiling_amendment is not None:
            planning_snapshot["continuation_ceiling_amendment"] = ceiling_amendment.model_dump()
        if total_ceiling_amendment is not None:
            planning_snapshot["continuation_total_ceiling_amendment"] = total_ceiling_amendment.model_dump()
        if working_allocation_amendment is not None:
            planning_snapshot["continuation_working_allocation_amendment"] = working_allocation_amendment.model_dump()
        if draft:
            return None, planning_snapshot

        declaration = settings.get("approvals", {}).get("paid_authorization", {})
        if declaration.get("confirmed") is not True:
            raise ValueError("non-draft S1/S3 continuation pricing requires its exact typed paid_authorization")
        card_path = _path(declaration.get("source"), "approvals.paid_authorization.source", file=True)
        expected_hash = declaration.get("sha256")
        if (not isinstance(expected_hash, str) or not re.fullmatch(r"[a-f0-9]{64}", expected_hash)
                or _sha(card_path) != expected_hash):
            raise ValueError("paid_authorization requires its exact declared source sha256")
        card_source = Source(path=str(card_path), sha256=expected_hash)
        try:
            card = FinancialAuthorization.model_validate(card_source.json())
            current = stamp(now)
            if (card.ledger_scope_id != scope_id
                    or card.continuation_authorization != continuation
                    or card.continuation_exposure_amendment != exposure_amendment
                    or card.continuation_budget_amendment != budget_amendment
                    or card.continuation_timing_proposal != timing_proposal
                    or card.continuation_resume_source != resume_source
                    or card.continuation_ceiling_amendment != ceiling_amendment
                    or card.continuation_total_ceiling_amendment != total_ceiling_amendment
                    or card.continuation_working_allocation_amendment != working_allocation_amendment
                    or stamp(card.approved_at) > current
                    or not stamp(card.valid_from) <= current < stamp(card.valid_until)):
                raise ValueError("typed continuation authority identity or window differs")
            _validate_o2_amendment(card, now=current, end=current)
        except (TypeError, ValueError) as exc:
            card_limit = ("EUR1000" if total_ceiling_amendment is not None else
                "EUR700" if ceiling_amendment is not None else
                "EUR500" if budget_amendment is not None else "EUR400")
            raise ValueError(f"non-draft continuation requires the exact current {card_limit} typed card") from exc
        paid_snapshot = {"authority": card_source.model_dump(),
            "continuation_authorization": card.continuation_authorization.model_dump(),
            "financial_policy_amendment": card.financial_policy_amendment.model_dump(),
            "legacy_usd_guard_correction": correction.model_dump(),
            "caps": card.caps.model_dump(), "batch_id": card.batch_id,
            "stage_id": card.stage_id, "scope_id": scope_id}
        if card.continuation_exposure_amendment is not None:
            paid_snapshot["continuation_exposure_amendment"] = card.continuation_exposure_amendment.model_dump()
        if card.continuation_budget_amendment is not None:
            paid_snapshot["continuation_budget_amendment"] = card.continuation_budget_amendment.model_dump()
            paid_snapshot["continuation_timing_proposal"] = card.continuation_timing_proposal.model_dump()
            paid_snapshot["continuation_resume_source"] = card.continuation_resume_source.model_dump()
        if card.continuation_ceiling_amendment is not None:
            paid_snapshot["continuation_ceiling_amendment"] = card.continuation_ceiling_amendment.model_dump()
        if card.continuation_total_ceiling_amendment is not None:
            paid_snapshot["continuation_total_ceiling_amendment"] = card.continuation_total_ceiling_amendment.model_dump()
        if card.continuation_working_allocation_amendment is not None:
            paid_snapshot["continuation_working_allocation_amendment"] = card.continuation_working_allocation_amendment.model_dump()
        return None, paid_snapshot
    if (continuation_ref is not None or guard_correction_ref is not None
            or exposure_amendment_ref is not None or budget_amendment_ref is not None
            or timing_proposal_ref is not None or resume_source_ref is not None
            or ceiling_amendment_ref is not None or total_ceiling_amendment_ref is not None
            or working_allocation_amendment_ref is not None):
        raise ValueError("the zero-new-reserve continuation cannot be combined with a reserve-release request")
    if not isinstance(request, dict):
        raise ValueError("pricing.pending_eur_reserve_release must be an exact supported pending request for acceptance or calibration")
    o2_request = request == _O2_RESERVE_RELEASE_REQUEST
    if o2_request:
        if stage != "acceptance":
            raise ValueError("the O2 reserve-release authority is limited to the one normal acceptance batch")
        working_eur, protected_eur = Decimal("302"), Decimal("0")
        requested_release = dict(_O2_RESERVE_RELEASE_REQUEST)
    elif stage in {"acceptance", "calibration"} and request == _EUR_RESERVE_RELEASE_REQUEST:
        working_eur, protected_eur = Decimal("264"), Decimal("36")
        requested_release = dict(_EUR_RESERVE_RELEASE_REQUEST)
    elif stage in {"acceptance", "calibration"} and request == _EUR15_RESERVE_RELEASE_REQUEST:
        working_eur, protected_eur = Decimal("279"), Decimal("21")
        requested_release = dict(_EUR15_RESERVE_RELEASE_REQUEST)
    elif stage in {"acceptance", "calibration"} and (cumulative := _cumulative_reserve_release_request(request)):
        additional, requested_release = cumulative
        working_eur, protected_eur = Decimal("279") + additional, Decimal("21") - additional
    else:
        raise ValueError("pricing.pending_eur_reserve_release must be an exact supported cumulative EUR reserve-release request")
    if draft:
        return requested_release, None

    declarations = {**settings.get("approvals", {}),
        **settings.get("stage_inputs", {}).get(stage, {}).get("approvals", {})}
    declaration = declarations.get("paid_authorization")
    if not isinstance(declaration, dict) or declaration.get("confirmed") is not True:
        raise ValueError("the pending EUR reserve release requires confirmed paid_authorization")
    from .financial_controls import (Caps, FinancialAuthorization, Source,
        has_explicit_eur_reserve_release)
    source_path = _path(declaration.get("source"), "approvals.paid_authorization.source", file=True)
    expected_hash = declaration.get("sha256")
    if (not isinstance(expected_hash, str) or not re.fullmatch(r"[a-f0-9]{64}", expected_hash)
            or hashlib.sha256(source_path.read_bytes()).hexdigest() != expected_hash):
        raise ValueError("paid_authorization requires its exact declared source sha256")
    source = Source(path=str(source_path), sha256=expected_hash)
    card = FinancialAuthorization.model_validate(source.json())
    scope_id = settings.get("ledger", {}).get("scope_id")
    caps = Caps.model_validate(card.caps.model_dump())
    if o2_request:
        from .financial_controls import _validate_o2_amendment
        if (card.ledger_scope_id != scope_id
                or Decimal(caps.project_eur) != Decimal("400")
                or Decimal(caps.working_eur) != Decimal("302")
                or Decimal(caps.protected_eur) != Decimal("0")
                or Decimal(caps.personal_cash_eur) != Decimal("400")):
            raise ValueError("paid_authorization must bind the exact O2 policy, ledger scope, EUR 13 previously approved release and EUR 400 whole/cash ceilings")
        try:
            _validate_o2_amendment(card, now=now, end=now)
        except ValueError as exc:
            raise ValueError("paid_authorization is missing, changed, stale or outside the O2 amendment scope") from exc
        snapshot = {"authority": source.model_dump(), "caps": caps.model_dump(), "scope_id": scope_id}
        return requested_release, snapshot
    if (card.ledger_scope_id != scope_id
            or Decimal(caps.project_eur) != Decimal("300")
            or Decimal(caps.working_eur) != working_eur
            or Decimal(caps.protected_eur) != protected_eur
            or Decimal(caps.working_eur) + Decimal(caps.protected_eur) != Decimal(caps.project_eur)):
        if request == _EUR_RESERVE_RELEASE_REQUEST:
            raise ValueError("paid_authorization must bind the current ledger scope and exact typed EUR 14 reserve release")
        raise ValueError("paid_authorization must bind the current ledger scope and exact typed reserve-release caps")
    snapshot = {"authority": source.model_dump(), "caps": caps.model_dump(), "scope_id": scope_id}
    if not has_explicit_eur_reserve_release(snapshot, now=now):
        raise ValueError("paid_authorization is missing, changed, stale, out of scope, or does not authorize the requested reserve release")
    if request == _EUR15_RESERVE_RELEASE_REQUEST or _cumulative_reserve_release_request(request):
        cumulative_request = _cumulative_reserve_release_request(request) is not None
        prior = declarations.get("prior_paid_authorization")
        if not isinstance(prior, dict) or prior.get("confirmed") is not True:
            raise ValueError("the additional release requires its exact source-bound prior reserve-release authorization")
        prior_path = _path(prior.get("source"), "approvals.prior_paid_authorization.source", file=True)
        prior_hash = prior.get("sha256")
        expected_prior_hash = _EUR29_AUTHORITY_SHA256 if cumulative_request else _EUR14_AUTHORITY_SHA256
        if (prior_hash != expected_prior_hash
                or hashlib.sha256(prior_path.read_bytes()).hexdigest() != prior_hash):
            raise ValueError("prior_paid_authorization must match the pinned, source-bound cumulative reserve-release authority")
        prior_source = Source(path=str(prior_path), sha256=prior_hash)
        prior_card = FinancialAuthorization.model_validate(prior_source.json())
        prior_caps = Caps.model_validate(prior_card.caps.model_dump())
        prior_snapshot = {"authority": prior_source.model_dump(), "caps": prior_caps.model_dump(),
            "scope_id": scope_id}
        expected_working, expected_protected = ((Decimal("279"), Decimal("21")) if cumulative_request
            else (Decimal("264"), Decimal("36")))
        expected_scope_caps = (prior_snapshot["scope_id"] == prior_card.ledger_scope_id
            and prior_caps == prior_card.caps
            and Decimal(prior_caps.project_eur) == Decimal("300")
            and Decimal(prior_caps.working_eur) == expected_working
            and Decimal(prior_caps.protected_eur) == expected_protected)
        prior_check_time = prior_card.approved_at if cumulative_request else now
        if (prior_card.ledger_scope_id != scope_id or not expected_scope_caps
                or not has_explicit_eur_reserve_release(prior_snapshot, now=prior_check_time)):
            raise ValueError("prior_paid_authorization is invalid for its pinned historical reserve-release proof")
    return requested_release, snapshot


def _validated_day_funding_context(release_snapshot: dict[str, Any] | None, *, draft: bool) -> bool:
    """Recognize only the exact DAY proposal/card emitted by its source validator."""
    if not isinstance(release_snapshot, dict):
        return False
    if draft:
        profile = release_snapshot.get("profile_id")
        expected_case_limit = "90" if profile == DAY_27H_PROFILE else "85"
        sources = ("directive", "o9_budget", "o16_ceiling", "o32_ceiling", "shared_history")
        expected_keys = {"schema_version", "kind", "directive", "grant_identity_sha256",
            "standing_policy_text_sha256", "o9_budget", "o16_ceiling", "o32_ceiling",
            "shared_history", "scope_id", "profile_id", "case_limit_eur",
            "reserve_release_eur", "funding_applied", "dispatch_authorized"}
        if profile == DAY_27H_PROFILE:
            sources += ("numeric_agreement",)
            expected_keys.update({"numeric_agreement", "agreed_expected_case_eur"})
        if (set(release_snapshot) != expected_keys
                or release_snapshot.get("kind") != "non-authorizing-day-financial-proposal"
                or profile not in DAY_PROFILES
                or release_snapshot.get("case_limit_eur") != expected_case_limit
                or release_snapshot.get("reserve_release_eur") != "0"
                or release_snapshot.get("funding_applied") is not False
                or release_snapshot.get("dispatch_authorized") is not False
                or not isinstance(release_snapshot.get("scope_id"), str)
                or not release_snapshot.get("scope_id")
                or not re.fullmatch(r"[a-f0-9]{64}", str(release_snapshot.get("grant_identity_sha256", "")))
                or not re.fullmatch(r"[a-f0-9]{64}", str(release_snapshot.get("standing_policy_text_sha256", "")))
                or any(not isinstance(release_snapshot.get(key), dict)
                    or not isinstance(release_snapshot[key].get("path"), str)
                    or not re.fullmatch(r"[a-f0-9]{64}", str(release_snapshot[key].get("sha256", "")))
                    for key in sources)
                or (profile == DAY_26H_PROFILE and "numeric_agreement" in release_snapshot)):
            return False
        return True
    required = ("authority", "day_directive_source", "day_scope_source", "day_o9_budget_source",
        "day_o16_ceiling_source", "day_o32_ceiling_source", "shared_history_snapshot", "caps")
    return (bool(release_snapshot.get("day_grant_identity_sha256"))
        and all(isinstance(release_snapshot.get(key), dict) for key in required)
        and all(isinstance(release_snapshot.get(key), str) and release_snapshot.get(key)
            for key in ("batch_id", "stage_id", "scope_id")))


def _validate_funding_budget(amounts: dict[str, Decimal], pending_release: dict[str, str] | None,
                             release_snapshot: dict[str, Any] | None, *, draft: bool,
                             now: datetime) -> None:
    commitment = sum((amounts.get(k, Decimal(0)) for k in
        ("primary", "replacements", "tax", "uncertainty", "optional")), Decimal(0))
    from .financial_controls import has_cal_cost_source, has_cal_financial_authority
    cal_draft = draft and has_cal_cost_source(release_snapshot, now=now)
    cal_paid = not draft and has_cal_financial_authority(release_snapshot, now=now)
    cal_path = cal_draft or cal_paid
    day_path = _validated_day_funding_context(release_snapshot, draft=draft)
    if (not cal_path and (amounts.get("total_limit", Decimal(300)) != 300
            or amounts.get("protected_buffer", Decimal(50)) != 50
            or amounts.get("working_limit", Decimal(250)) != 250)):
        raise ValueError("pricing.funding must preserve the $300 cap, $250 working limit and $50 protected buffer")
    if commitment > amounts.get("total_limit", Decimal(300)):
        from .financial_controls import (has_o3_continuation_cost_source,
            _has_source_bound_o3_continuation)
        if draft and has_o3_continuation_cost_source(release_snapshot, now=now):
            pass  # A DRAFT is non-authorizing; typed O3 and EUR ledger checks follow.
        elif not draft and _has_source_bound_o3_continuation(release_snapshot, now=now):
            pass  # The exact card is checked again against retained exposure at admission.
        elif not cal_path and not day_path:
            raise ValueError("pricing.funding commitment exceeds the unchanged $300 USD limit without source-bound O3 continuation")
    if commitment > Decimal("250"):
        if pending_release is None:
            from .financial_controls import (has_o3_continuation_cost_source,
                legacy_usd_budget_exceeded)
            if draft and has_o3_continuation_cost_source(release_snapshot, now=now):
                pass
            elif cal_draft:
                pass  # Draft-only CAL proposal; exact card and shared EUR ledger gate activation.
            elif day_path:
                pass  # The source-validated DAY proposal/card gates the same cumulative declaration.
            elif draft:
                raise ValueError("pricing.funding exceeds the $250 USD working limit without an explicit EUR 14 reserve-release request")
            elif not cal_paid and not day_path and (release_snapshot is None or legacy_usd_budget_exceeded(commitment, release_snapshot, now=now)):
                raise ValueError("pricing.funding exceeds the $250 USD working limit without a current source-bound continuation")
        if not draft:
            from .financial_controls import legacy_usd_budget_exceeded
            if pending_release is not None and legacy_usd_budget_exceeded(commitment, release_snapshot, now=now):
                if pending_release == _EUR_RESERVE_RELEASE_REQUEST:
                    raise ValueError("pricing.funding exceeds the $250 USD working limit without current source-bound EUR 14 approval")
                raise ValueError("pricing.funding exceeds the $250 USD working limit without current source-bound reserve-release approval")


def _cost_payload(settings, root, *, stage: str | None = None, draft: bool = False):
    """One immutable source for every stage; amounts must be supplied from real prices."""
    pricing = settings.get("pricing")
    if not isinstance(pricing, dict) or pricing.get("reviewed") is not True:
        raise ValueError("pricing.reviewed and dated real source prices are required; fixture prices are forbidden")
    source = _path(pricing.get("source"), "pricing.source", file=True)
    if "tests/fixtures" in str(source) or pricing.get("fixture_scope"):
        raise ValueError("test fixture prices cannot authorize a campaign")
    checked = str(pricing.get("checked_on", ""))
    if date.fromisoformat(checked) > datetime.now(timezone.utc).date():
        raise ValueError("pricing.checked_on cannot be future-dated")
    week_lifetime_cap = settings.get("stage_inputs", {}).get("week", {}).get(
        "workflow_lifetime_cap_seconds", 1200)
    if stage == "week" and (type(week_lifetime_cap) is not int or not 1200 <= week_lifetime_cap <= 21600):
        raise ValueError("stage_inputs.week.workflow_lifetime_cap_seconds must be an integer from 1200 through 21600")
    if stage == "week" and week_lifetime_cap > 1200 and pricing.get("week_workflow_lifetime_cap_seconds") != week_lifetime_cap:
        raise ValueError("pricing.week_workflow_lifetime_cap_seconds must price the exact proposed WEEK workflow cap")
    workflow_profiles = set()
    if stage != "week":
        from .failure_waiver import source_waiver
        acceptance_waived = source_waiver(settings) is not None
        for configured_stage, inputs in settings.get("stage_inputs", {}).items():
            if configured_stage not in STAGES or not isinstance(inputs, dict):
                continue
            profile_names = ("workflow_profile", "failure_workflow_profile")
            if configured_stage == "acceptance" and acceptance_waived:
                # The source-bound waiver selects only V-S1/V-S3, so the registered
                # failure profile is not part of this reduced campaign's priced scope.
                profile_names = ("workflow_profile",)
            for name in profile_names:
                profile = inputs.get(name)
                if profile is not None:
                    workflow_profiles.add(profile)
    declared_profiles = pricing.get("workflow_profiles", [])
    if stage == "week":
        # WEEK consumes the two original short-study templates only. Profiles
        # and prices for unrelated stages are not part of its financial source.
        selected_aliases = {"s1", "s3"}
    elif (not isinstance(declared_profiles, list) or len(set(declared_profiles)) != len(declared_profiles)
            or set(declared_profiles) != workflow_profiles):
        if workflow_profiles:
            raise ValueError("pricing.workflow_profiles must exactly bind every selected finite workflow profile")
        if declared_profiles:
            raise ValueError("pricing.workflow_profiles must be empty when no validation profile is selected")
    templates = {}
    if stage != "week" and workflow_profiles:
        selected_aliases = set()
        if ACCEPTANCE_PROFILE in workflow_profiles:
            selected_aliases.update({"s1_acceptance", "s3_acceptance"})
        if FAILURE_PROFILE in workflow_profiles:
            selected_aliases.update({"aws_failure", "azure_failure", "gcp_failure"})
        if CALIBRATION_PROFILE in workflow_profiles:
            selected_aliases.add("calibration")
        if DAY_PROFILES & set(workflow_profiles):
            selected_aliases.add("day")
        if not selected_aliases:
            raise ValueError("selected validation workflow profiles do not bind a finite priced config set")
    elif stage != "week":
        selected_aliases = set(CONFIGS)
    for alias, path in CONFIGS.items():
        if alias not in selected_aliases:
            continue
        data = yaml.safe_load((root / path).read_text())
        config_id = "exp-003-acceptance" if alias == "s3_acceptance" else data["config_id"]
        category = "acceptance" if "acceptance" in alias or "failure" in alias else alias
        prices = pricing.get("components", {}).get(category)
        if not isinstance(prices, dict):
            raise ValueError(f"supply pricing.components.{category} for all selected clouds")
        rows = {}
        for provider in data["selected_providers"]:
            components = prices.get(provider)
            if not isinstance(components, dict) or set(components) != set(COST_COMPONENTS):
                raise ValueError(f"pricing.components.{category}.{provider} requires {', '.join(COST_COMPONENTS)}")
            normalized = {}
            for name, value in components.items():
                if type(value) in {int, float, str}:
                    value = {"amount_usd": value, "quantity": "1", "unit": "complete-workflow component",
                        "inclusion_rule": f"Reviewed {category}/{provider}/{name} in {source}",
                        "funding_bucket": name if name in {"tax", "uncertainty"} else "primary"}
                if not isinstance(value, dict) or not all(k in value for k in ("amount_usd", "quantity", "unit", "inclusion_rule", "funding_bucket")):
                    raise ValueError(f"set actual priced USD amount for pricing.components.{category}.{provider}.{name}")
                try:
                    amount = Decimal(str(value["amount_usd"]))
                    quantity = Decimal(str(value["quantity"]))
                except InvalidOperation as exc:
                    raise ValueError(f"set finite real price component {category}.{provider}.{name}") from exc
                if not amount.is_finite() or amount < 0 or not quantity.is_finite() or quantity <= 0:
                    raise ValueError("price components require finite nonnegative amounts and positive quantities")
                normalized[name] = {**value, "amount_usd": str(amount), "quantity": str(quantity)}
            regions = sorted(set(data["provider_configs"][provider]["regions"].values()))
            transfer = pricing.get("result_transfer", {}).get(category, {}).get(provider)
            if not isinstance(transfer, dict):
                raise ValueError(f"supply priced pricing.result_transfer.{category}.{provider} payload and protocol allowances")
            rows[provider] = {"envelope_id": f"{config_id}-{provider}", "provider": provider,
                "priced_on": checked, "source_kind": "provider-price-input", "regions": regions,
                "unit_basis": "one-two-vm-provider-run", "components": normalized,
                "result_transfer": transfer}
            from .financial_controls import transfer_terms
            transfer_terms(rows[provider])
        templates[config_id] = rows
    funding = pricing.get("funding")
    if not isinstance(funding, dict):
        raise ValueError("supply reviewed pricing.funding from run register, preserving $300 cap/$50 buffer")
    allowed_funding = {"primary", "replacements", "tax", "uncertainty", "optional", "primary_forecast", "working_limit", "protected_buffer", "total_limit"}
    if set(funding) - allowed_funding or not {"primary", "replacements", "tax", "uncertainty"} <= set(funding):
        raise ValueError("pricing.funding must name reviewed primary/replacements/tax/uncertainty amounts")
    from .admission import _decimal
    amounts = {k: _decimal(v, f"pricing.funding.{k}") for k, v in funding.items()}
    financial_check_time = datetime.now(timezone.utc)
    pending_release, release_snapshot = _reserve_release_policy(settings, stage, draft=draft,
        now=financial_check_time)
    _validate_funding_budget(amounts, pending_release, release_snapshot, draft=draft,
        now=financial_check_time)
    support = _support_payloads(settings)
    aws_raw = (json.dumps(support["aws"], indent=2, sort_keys=True) + "\n").encode()
    profile_bindings = []
    for profile in sorted(workflow_profiles):
        spec = PROFILE_SPECS[profile]
        binding = {"profile_id": profile, "stage": spec["stage"],
            "lifetime_cap_seconds": spec["cap_seconds"], "allowance": spec["allowance"]}
        if profile in DAY_PROFILES:
            binding.update(coordination_reserve_seconds=spec["barrier_seconds"],
                provider_registration_timeout_seconds=spec["provider_registration_seconds"])
        profile_bindings.append(binding)
    result = {"schema_version": 1, "cost_input_id": pricing.get("id") or f"operator-prices-{checked}",
        "prices_checked_on": checked, "source_scope": [str(source)], "source_sha256": _sha(source),
        "source_identity_kind": "operator-reviewed-dated-price-source", "currency": "USD",
        "funding": funding,
        "live_quote": False,
        "provider_support": {"aws": {"sha256": hashlib.sha256(aws_raw).hexdigest(),
            "per_region_usd": str(support["aws"]["worst_planned_cost_per_region"])}},
        "provider_run_envelope_templates": templates}
    if stage == "week":
        result["workflow_lifetime_cap_seconds"] = week_lifetime_cap
    if pending_release is not None:
        # This declaration records a proposal only. FinancialAuthorization is
        # re-read and validated before any non-draft activation or reservation.
        result["normalization"] = {"reserve_release": pending_release}
    if isinstance(release_snapshot, dict) and release_snapshot.get("kind") == "non-authorizing-day-financial-proposal":
        result["day_financial_proposal"] = release_snapshot
    if isinstance(pricing.get("cal_s1_scope"), dict):
        result["calibration_financial_proposal"] = {
            "kind": "non-authorizing-cal-s1-cost-proposal",
            "cal_ceiling_amendment": pricing.get("cal_ceiling_amendment"),
            "cal_prior_budget_amendment": pricing.get("cal_prior_budget_amendment"),
            "scope_id": pricing["cal_s1_scope"].get("scope_id"),
            "batch_id": pricing["cal_s1_scope"].get("batch_id"),
            "stage_id": settings.get("_cal_frozen_stage_id"),
            "reserve_release_eur": "0"}
    if workflow_profiles:
        result["workflow_profiles"] = profile_bindings
        result["refresh_required_before_paid_execution"] = False
    return result


def _support_payloads(settings):
    pricing = settings["pricing"]
    source = _path(pricing.get("source"), "pricing.source", file=True)
    expiry = pricing.get("expiry", {})
    try:
        step = Decimal(str(expiry["aws"]["automation_step_price"]))
        second = Decimal(str(expiry["aws"]["script_second_price"]))
        azure_rate = Decimal(str(expiry["azure"]["automation_rate_per_job_minute"]))
        azure_bound = Decimal(str(expiry["azure"]["job_minutes_bound"]))
    except (KeyError, TypeError, InvalidOperation) as exc:
        raise ValueError("supply real pricing.expiry AWS step/second and Azure per-minute rates/job bound") from exc
    if any(not n.is_finite() or n < 0 for n in (step, second, azure_rate)) or not azure_bound.is_finite() or azure_bound <= 0:
        raise ValueError("expiry prices must be finite nonnegative values and Azure job bound positive")
    aws_total = float((step * 2 + second * 330).quantize(Decimal("0.0001"), rounding=ROUND_CEILING))
    aws = {"id": f"aws-expiry-{pricing['checked_on']}", "checked_on": str(pricing["checked_on"]),
        "source": str(source), "currency": "USD", "automation_step_price": float(step),
        "script_second_price": float(second), "planned_steps_per_region": 2,
        "discovery_horizon_seconds_per_region": 300, "planned_action_seconds_per_region": 330,
        "worst_planned_cost_per_region": aws_total, "worst_planned_cost_for_two_regions": round(aws_total * 2, 4),
        "free_tier_assumed": False}
    azure = {"source_id": f"azure-expiry-{pricing['checked_on']}", "date": str(pricing["checked_on"]),
        "sha256": _sha(source), "automation_rate_per_job_minute": float(azure_rate),
        "job_minutes_bound": float(azure_bound)}
    gcp = {"id": f"gcp-support-{pricing['checked_on']}", "prices_checked_on": str(pricing["checked_on"]),
        "source_path": str(source), "source_sha256": _sha(source), "template_support_cost_usd": 0,
        "placement_policy_support_cost_usd": 0, "rationale": expiry.get("gcp", {}).get("zero_support_rationale")}
    if not gcp["rationale"]:
        raise ValueError("verify pricing.expiry.gcp.zero_support_rationale against actual documented source")
    return {"aws": aws, "azure": azure, "gcp": gcp}


def _bootstrap(prebuilt_bundle=None):
    # Existing source/patch identities verified by SourceBuild, not invented prices.
    return {"sources": [
        {"tool": "sockperf", "source_url": "https://codeload.github.com/Mellanox/sockperf/tar.gz/5ebd327da983225321818c0355db922515e026bd",
         "source_reference": "sockperf-5ebd327da983225321818c0355db922515e026bd", "archive_name": "sockperf.tar.gz",
         "source_sha256": "a35a1daf310551b9f675af4fb7d95a6a10389fda4c7605d70a21554be0773f8e",
         "upstream_commit": "5ebd327da983225321818c0355db922515e026bd",
         "observation_patch_path": "tool_patches/sockperf-3.10-acquisition.patch",
         "observation_patch_sha256": "bfee91183037577a0861c24c27dd9c644134a644ac2edead0ab460f4875ac5fc"},
        {"tool": "iperf3", "source_url": "https://codeload.github.com/esnet/iperf/tar.gz/2acfcfe94e928e74542c9f107e02aa6dd4748a79",
         "source_reference": "iperf-2acfcfe94e928e74542c9f107e02aa6dd4748a79", "archive_name": "iperf3.tar.gz",
         "source_sha256": "d6b4d2c7b20157c5b7fbd2de66f22bd3428958b5f2e28899151b6e22745886fe",
         "upstream_commit": "2acfcfe94e928e74542c9f107e02aa6dd4748a79",
         "observation_patch_path": "tool_patches/iperf-3.17.1-acquisition.patch",
         "observation_patch_sha256": "0289cff268d6baba375d519d4643afc92f4f54fc482b64455ec6588d49556fa7"}],
        "remote_root": "/var/lib/cnb", "workspace": "/var/lib/cnb/work",
        "results_workspace": "/var/lib/cnb/results", "install_prefix": "/var/lib/cnb/install",
        **({"prebuilt_bundle": copy.deepcopy(prebuilt_bundle)} if prebuilt_bundle is not None else {})}


def provider_scope(providers):
    keys = {"aws": ("account_id", "ami_ids"), "azure": ("subscription_id", "tenant_id", "selected_image"),
            "gcp": ("project_id", "images")}
    return {provider: {key: options[key] for key in keys[provider]} for provider, options in providers.items()}


def _review_from_prepared(settings, prepared):
    """Use actual saved acceptance identities plus explicit operator confirmations.

    The operator records only observations/source paths in the one settings file;
    internal review documents, attempt IDs and hashes are generated here.
    """
    entries = {entry["entry_id"]: entry for entry in prepared.get("entries", [])}
    from .failure_waiver import (NORMAL_ENTRIES, bind_prepared_acceptance,
        registered_failure_record, source_waiver, validate_prepared_binding)
    selected_waiver = source_waiver(settings)
    waived = set(entries) == set(NORMAL_ENTRIES)
    if prepared.get("stage") != "acceptance" or not (
            set(entries) == {"V-S1", "V-S3", "V-A-FAIL", "V-Z-FAIL", "V-G-FAIL"}
            or waived and selected_waiver is not None):
        raise ValueError("paid_acceptance source must be a complete strict stage or an explicitly waived reduced stage")
    if waived:
        binding = bind_prepared_acceptance(selected_waiver, [entries[name] for name in NORMAL_ENTRIES])
        declared = prepared.get("failure_waiver")
        if declared is not None:
            validate_prepared_binding(declared, [entries[name] for name in NORMAL_ENTRIES])
            if declared != binding:
                raise ValueError("prepared acceptance failure waiver does not match current source/run identities")
        review = {"schema_version": 1, "repository_root": prepared["repository_root"],
            "accepted_campaigns": [entries[name]["parent_manifest_path"] for name in NORMAL_ENTRIES],
            "accepted_runtime_configs": {entries[name]["parent_manifest_path"]: {
                "path": entries[name]["runtime_config_path"],
                "sha256": _sha(_path(entries[name]["runtime_config_path"], "accepted runtime", file=True))}
                for name in NORMAL_ENTRIES}}
        return review, registered_failure_record(binding)
    checks = {}
    declarations = settings.get("stage_inputs", {}).get("acceptance", {}).get("failure_checks", {})
    for registered, provider in (("V-A-FAIL", "aws"), ("V-Z-FAIL", "azure"), ("V-G-FAIL", "gcp")):
        entry = entries[registered]
        parent = json.loads(_path(entry["parent_manifest_path"], "acceptance manifest", file=True).read_text())
        declaration = declarations.get(registered, {})
        reuse = declaration.get("reuse") if isinstance(declaration, dict) else None
        if reuse is not None:
            from .acceptance_review import _failure_review, _runtime_scope_sha256
            if not isinstance(reuse, dict):
                raise ValueError(f"failure_checks.{registered}.reuse must identify a source-bound completed check")
            reuse_path = _path(reuse.get("source"), f"failure_checks.{registered}.reuse.source", file=True)
            reuse_hash = reuse.get("sha256")
            if not isinstance(reuse_hash, str) or _sha(reuse_path) != reuse_hash:
                raise ValueError(f"failure_checks.{registered}.reuse source hash differs")
            _failure_review({"path": str(reuse_path), "sha256": reuse_hash}, required_entries={registered})
            reused_review = yaml.safe_load(reuse_path.read_text(encoding="utf-8"))
            reused = reused_review["checks"][registered]
            config_path = _path(entry["config_path"], f"{registered} config", file=True)
            runtime_path = _path(entry["runtime_config_path"], f"{registered} runtime config", file=True)
            identity = reused.get("config_identity", {})
            if (identity.get("config_sha256") != _sha(config_path)
                    or identity.get("source_config_sha256") != entry["source_config_sha256"]
                    or identity.get("runtime_scope_sha256") != _runtime_scope_sha256(runtime_path)
                    or identity.get("implementation_git_commit") != parent.get("implementation_git_commit")):
                raise ValueError(f"reused {registered} failure evidence does not match the exact prepared config/runtime sources")
            checks[registered] = reused
            continue
        config_path = _path(entry["config_path"], f"{registered} config", file=True)
        runtime_path = _path(entry["runtime_config_path"], f"{registered} runtime config", file=True)
        runtime = json.loads(runtime_path.read_text(encoding="utf-8"))
        if Path(runtime.get("initialized_campaign_manifest", "")) != Path(entry["parent_manifest_path"]):
            raise ValueError(f"{registered} runtime config does not belong to its prepared attempt")
        from .acceptance_review import _runtime_scope_sha256
        checks[registered] = {"provider": provider, "attempt_id": parent["campaign_id"],
            "config_identity": {"config_path": str(config_path), "config_sha256": _sha(config_path),
                "source_config_sha256": entry["source_config_sha256"],
                "runtime_config_path": str(runtime_path), "runtime_config_sha256": _sha(runtime_path),
                "runtime_scope_sha256": _runtime_scope_sha256(runtime_path),
                "implementation_git_commit": parent.get("implementation_git_commit")}}
        row = declaration
        for action in ("server_failure", "expiry", "cleanup"):
            observation = row.get(action, {})
            if observation.get("confirmed") is not True:
                raise ValueError(f"record supervised acceptance.failure_checks.{registered}.{action} confirmation and actual source before research")
            source = _path(observation.get("source"), f"failure_checks.{registered}.{action}.source", file=True)
            checks[registered][action] = {"status": "passed", "source_path": str(source), "source_sha256": _sha(source)}
        controller = row.get("controller_loss", {})
        if controller.get("confirmed") is True:
            source = _path(controller.get("source"), f"failure_checks.{registered}.controller_loss.source", file=True)
            checks[registered]["controller_loss"] = {"status": "passed", "source_path": str(source), "source_sha256": _sha(source)}
        elif controller.get("waived") is True and isinstance(controller.get("reason"), str) and controller["reason"].strip():
            source = _path(controller.get("source"), f"failure_checks.{registered}.controller_loss.waiver_source", file=True)
            recovery = row.get("ordinary_recovery", {})
            if recovery.get("confirmed") is not True:
                raise ValueError(f"physical controller-loss waiver for {registered} requires actual ordinary_recovery evidence")
            recovery_source = _path(recovery.get("source"), f"failure_checks.{registered}.ordinary_recovery.source", file=True)
            checks[registered]["controller_loss"] = {"status": "waived", "source_path": str(source),
                "source_sha256": _sha(source), "reason": controller["reason"].strip()}
            checks[registered]["ordinary_recovery"] = {"status": "passed", "source_path": str(recovery_source),
                "source_sha256": _sha(recovery_source)}
        else:
            raise ValueError(f"record supervised acceptance.failure_checks.{registered}.controller_loss as passed or explicitly waived with a source")
    accepted = [entries[key] for key in ("V-S1", "V-S3")]
    review = {"schema_version": 1, "repository_root": prepared["repository_root"],
        "accepted_campaigns": [row["parent_manifest_path"] for row in accepted],
        "accepted_runtime_configs": {row["parent_manifest_path"]: {"path": row["runtime_config_path"],
            "sha256": _sha(_path(row["runtime_config_path"], "accepted runtime", file=True))} for row in accepted}}
    return review, {"schema_version": 1, "checks": checks}


def _write_evidence(directory, declarations, scope, settings):
    refs = {}
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    for key, declaration in declarations.items():
        source = _path(declaration["source"], f"approvals.{key}.source", file=True)
        # Explicit operator declarations supplement, never replace, the actual source.
        evidence = {**declaration.get("fields", {}), "evidence_id": f"operator-{key}-{_sha(source)[:16]}",
                    "source_path": str(source), "source_sha256": _sha(source)}
        if key == "paid_acceptance":
            # The review source itself lists actual completed acceptance
            # manifests and registered failure evidence; no asserted wrapper pass.
            review = yaml.safe_load(source.read_text())
            if isinstance(review, dict) and review.get("stage") == "acceptance":
                original = source
                review, failures = _review_from_prepared(settings, review)
                failure_path = directory / "registered-failure-review.yaml"
                failure_path.write_text(yaml.safe_dump(failures, sort_keys=True))
                review["registered_failure_review"] = str(failure_path)
                review["prepared_stage_source"] = {"path": str(original), "sha256": _sha(original)}
                source = directory / "acceptance-scope-review.yaml"
                source.write_text(yaml.safe_dump(review, sort_keys=True))
                evidence.update(source_path=str(source), source_sha256=_sha(source))
            if not isinstance(review, dict) or not isinstance(review.get("accepted_campaigns"), list):
                raise ValueError("paid_acceptance source must list actual accepted_campaigns paths and registered_failure_review path")
            evidence["accepted_campaigns"] = [{"path": str(_path(p, "accepted_campaigns", file=True)),
                "sha256": _sha(Path(p))} for p in review["accepted_campaigns"]]
            failure = _path(review.get("registered_failure_review"), "registered_failure_review", file=True)
            evidence["registered_failure_review"] = {"path": str(failure), "sha256": _sha(failure)}
            evidence["repository_root"] = review["repository_root"]
            evidence["requested_provider_scope"] = scope
        path = directory / f"{key}.json"
        atomic_write_json(path, evidence)
        refs[key] = str(path)
    return refs


def _frozen_config(data, alias, settings, entry_id):
    data = copy.deepcopy(data)
    stage_inputs = settings.get("stage_inputs", {})
    workflow_profile = None
    if alias in {"s1_acceptance", "s3_acceptance"}:
        workflow_profile = stage_inputs.get("acceptance", {}).get("workflow_profile")
    elif alias in {"aws_failure", "azure_failure", "gcp_failure"}:
        workflow_profile = stage_inputs.get("acceptance", {}).get("failure_workflow_profile")
    elif alias == "calibration":
        workflow_profile = stage_inputs.get("calibration", {}).get("workflow_profile")
    elif alias == "day":
        workflow_profile = stage_inputs.get("day", {}).get("workflow_profile")
    if workflow_profile is not None:
        data["admission"]["workflow_profile"] = workflow_profile
        data["admission"]["lifetime_cap_seconds"] = profile_spec(workflow_profile)["cap_seconds"]
    if alias == "s3_acceptance":
        data["config_id"] = "exp-003-acceptance"
        data["mode"] = "acceptance"
        data["benchmark"]["measured_seconds"] = 10
        data["benchmark"]["common_n"] = {"state": "pending", "common_n": None,
            "source_campaign_id": None, "source_sha256": None, "plateau_found": None}
        data["admission"].update(requires_common_n=False, requires_schedule=False)
    if alias in {"day", "s1", "s3"}:
        data["benchmark"]["common_n"] = _common_n(settings)
    for provider in data["selected_providers"]:
        pc = data["provider_configs"][provider]
        pc["security"]["controller_cidr"] = {"value": settings["providers"][provider]["controller_cidr"]}
        if pc["placement"].get("name"):
            # Unique actual membership is still verified by each provider driver.
            pc["placement"]["name"] = f"cnb-{entry_id.lower()}-{uuid.uuid4().hex[:10]}"
    return data


def prepare_stage(plan: dict, settings: dict, root: Path, state_root: Path,
                  results_root: Path, clock, *, draft: bool = False) -> dict[str, Any]:
    """Prepare identities durably; only read-only identity commands may run."""
    if draft and plan.get("stage") not in {"acceptance", "calibration", "day", "week"}:
        raise ValueError("unapproved drafts require a supported acceptance, calibration, DAY, or complete WEEK stage")
    errors = validate_stage_inputs(plan, settings, root, local_preparation=True, draft=draft)
    if errors:
        raise ValueError("; ".join(errors))
    root = Path(root).resolve()
    stage = plan["stage"]
    inputs = settings["stage_inputs"][stage]
    auxiliary_opt_in = inputs.get("azure_auxiliary_cleanup", False)
    if type(auxiliary_opt_in) is not bool:
        raise ValueError("stage_inputs.azure_auxiliary_cleanup must be an explicit boolean")
    selected = _selected(plan, settings)
    selected_entry_ids = {entry_id for entry_id, _alias in selected}
    if auxiliary_opt_in:
        expected_profile = (ACCEPTANCE_PROFILE if stage == "acceptance" else
            CALIBRATION_PROFILE if stage == "calibration" else
            DAY_27H_PROFILE if stage == "day" else None)
        expected_entries = ({"V-S1", "V-S3"} if stage == "acceptance" else
            {"CAL-S1"} if stage == "calibration" else {"DAY"})
        if (not draft or expected_profile is None or inputs.get("workflow_profile") != expected_profile
                or settings.get("providers", {}).get("azure", {}).get("subscription_id")
                    != "188a5848-76fb-4d57-8f2a-32c09284d486"
                or selected_entry_ids != expected_entries):
            raise ValueError("Azure auxiliary cleanup requires an unapproved supported-profile draft selecting the exact normal pair, CAL-S1, or checkpointed DAY in the reviewed subscription")
    now = _now(clock)
    stage_id = f"{stage}-{now:%Y%m%dT%H%M%SZ}-{uuid.uuid4().hex[:8]}"
    private = Path(state_root) / stage_id
    private.mkdir(parents=True, mode=0o700)
    private.chmod(0o700)
    stage_private = private
    result = Path(results_root) / stage_id
    result.mkdir(parents=True)
    if stage == "calibration":
        settings["_cal_frozen_stage_id"] = stage_id
    # A CAL-only finance binding has distinct reviewed scope and must not
    # replace a retained acceptance/WEEK cost snapshot in the shared state root.
    cost_path = (stage_private / "cost-inputs.json" if stage == "calibration"
        and isinstance(settings.get("pricing", {}).get("cal_s1_scope"), dict)
        else Path(state_root) / "cost-inputs.json")
    cost_payload = _cost_payload(settings, root, stage=stage, draft=draft)
    serialized = json.dumps(cost_payload, indent=2, sort_keys=True) + "\n"
    if cost_path.exists() and cost_path.read_text() != serialized:
        raise ValueError("reviewed prices changed: preserve the existing ledger and use its source reconciliation workflow before preparing another stage")
    if not cost_path.exists():
        atomic_write_json(cost_path, cost_payload)
    ledger = settings.get("ledger", {})
    ledger_path = _path(ledger.get("path"), "ledger.path")
    if not ledger.get("scope_id"):
        raise ValueError("ledger.scope_id must identify one shared thesis budget")
    if draft:
        approvals = _approval_paths(private / "approvals", stage)
        if auxiliary_opt_in:
            approvals["azure_shared_cleanup"] = str(private / "approvals" / "azure_shared_cleanup.json")
    else:
        approvals = _write_evidence(private / "approvals", _gate_rows(settings, stage), provider_scope(settings["providers"]), settings)
    support_dir = Path(state_root) / "support-inputs"
    support_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    support_paths = {}
    for provider, payload in _support_payloads(settings).items():
        path = support_dir / f"{provider}.json"
        text = json.dumps(payload, indent=2, sort_keys=True) + "\n"
        if path.exists() and path.read_text() != text:
            raise ValueError("provider support pricing changed; reconcile the existing budget source first")
        if not path.exists():
            atomic_write_json(path, payload)
        support_paths[provider] = path
    generated = root / "configs" / ("tests" if stage == "acceptance" else "experiments") / "campaign-generated" / stage_id
    generated.mkdir(parents=True)
    bootstrap_path = private / "bootstrap.yaml"
    bootstrap_path.write_text("#cloud-config\n# Provider-native authenticated host-key bootstrap is generated by the existing provider drivers.\n{}\n")
    session = f"campaign-{stage_id}"
    entries = []
    config_paths = {}
    schedule_rows = []
    source_configs = {}
    azure_cleanup_owners = []
    azure_parent_snapshots = {}
    for index, (entry_id, alias) in enumerate(selected):
        template = root / plan.get("configs", {}).get(alias, CONFIGS[alias])
        data = _frozen_config(yaml.safe_load(template.read_text()), alias, settings, entry_id)
        if stage == "acceptance" and entry_id.endswith("FAIL"):
            profile = settings.get("stage_inputs", {}).get(stage, {}).get("failure_workflow_profile")
        else:
            profile = settings.get("stage_inputs", {}).get(stage, {}).get("workflow_profile")
        if profile is not None:
            spec = profile_spec(profile)
            if spec is None or spec["stage"] != stage:
                raise ValueError(f"unsupported workflow_profile for {stage}")
            data["admission"]["workflow_profile"] = profile
            data["admission"]["lifetime_cap_seconds"] = spec["cap_seconds"]
            data["admission"]["requires_schedule"] = stage == "day"
            provider_registration = spec["provider_registration_seconds"]
            data["options"]["provisioning_timeout_seconds"] = spec["allowance"]["provision_seconds"]
            data["options"]["readiness_timeout_seconds"] = spec["allowance"]["readiness_seconds"]
            data["options"]["cleanup_timeout_seconds"] = spec["allowance"]["cleanup_seconds"]
        else:
            provider_registration = None
            if stage == "week":
                    week_cap = settings.get("stage_inputs", {}).get("week", {}).get(
                        "workflow_lifetime_cap_seconds", 1200)
                    data["admission"]["lifetime_cap_seconds"] = week_cap
                    if week_cap > 1200:
                        data["admission"]["week_workflow_lifetime_cap_seconds"] = week_cap
        priced_rows = cost_payload["provider_run_envelope_templates"][data["config_id"]]
        estimated = rounded_provider_cost_total({provider: priced_rows[provider]
            for provider in data["selected_providers"]})
        data["admission"].update(cost_input_id=cost_payload["cost_input_id"],
            prices_checked_on=cost_payload["prices_checked_on"],
            cost_input_sha256={"value": cost_payload["source_sha256"]},
            estimated_cost_usd={"value": float(estimated)})
        data["scheduled_start"] = None
        config_path = generated / f"{entry_id.lower()}.yaml"
        config_path.write_text(yaml.safe_dump(data, sort_keys=False))
        source_configs[entry_id] = (config_path, data)
        config_paths[data["config_id"]] = config_path
        providers = data["selected_providers"]
        allowance = _allowance(settings, stage, providers, entry_id=entry_id)
        prep = sum(allowance[k] for k in ("registration_seconds", "provision_seconds", "readiness_seconds", "stabilization_seconds"))
        if profile:
            prep += profile_spec(profile)["barrier_seconds"]
        if stage == "week":
            parts = entry_id.split("-")
            day = int(parts[2][1:])
            window = parts[3].lower()
            date_utc = date.fromisoformat(str(inputs["first_day_utc"])) + timedelta(days=day - 1)
            scheduled = _utc(f"{date_utc}T{inputs['windows_utc'][window]}+00:00", "WEEK window")
        elif stage == "acceptance" and entry_id in {"V-S1", "V-S3"} and profile != ACCEPTANCE_PROFILE:
            scheduled = _utc(inputs["start_utc"], "acceptance.start_utc")
            window = None
        elif stage == "acceptance" and entry_id in {"V-S1", "V-S3"} and profile == ACCEPTANCE_PROFILE:
            scheduled = None
            window = None
        elif stage == "calibration" and profile == CALIBRATION_PROFILE:
            scheduled = None
            window = None
        elif stage != "acceptance":
            scheduled = _utc(inputs["start_utc"], f"{stage}.start_utc")
            window = "night"
        else:
            scheduled = None
            window = None
        launch_at = scheduled - timedelta(seconds=prep) if scheduled else now
        if profile == ACCEPTANCE_PROFILE and entry_id in {"V-S1", "V-S3"}:
            launch_at = _utc(_profile_dispatch_window(inputs, "acceptance",
                _profile_execution_window(inputs, "acceptance"))["not_before_utc"],
                "acceptance.dispatch_window_utc.not_before_utc")
        elif profile == CALIBRATION_PROFILE:
            launch_at = _utc(_profile_dispatch_window(inputs, "calibration",
                _profile_execution_window(inputs, "calibration"))["not_before_utc"],
                "calibration.dispatch_window_utc.not_before_utc")
        if scheduled and launch_at <= now and stage != "week":
            raise ValueError(f"{entry_id}: setup lead time is already missed; explicitly review new timing, no backfill")
        end = (scheduled or now) + timedelta(seconds=allowance["measurement_seconds"] + allowance["measurement_shutdown_seconds"] + allowance["retrieval_seconds"] + allowance["cleanup_seconds"])
        if _utc(settings["credential_refresh"]["valid_through_utc"], "credential_refresh.valid_through_utc") < end:
            raise ValueError(f"credential_refresh evidence does not cover {entry_id} through cleanup")
        if scheduled:
            schedule_rows.append([entry_id, data["config_id"], data["experiment_id"], scheduled.isoformat(), window, data["admission"]["priority"]])
        scenario = "S1" if alias in {"s1", "s1_acceptance"} else "S3" if alias in {"s3", "s3_acceptance"} else None
        entries.append({"entry_id": entry_id, "config_alias": alias, "scenario": scenario,
            "priority": data["admission"]["priority"], "config_path": str(config_path), "scheduled_start": scheduled.isoformat() if scheduled else None,
            "launch_at": launch_at.isoformat(), "private_root": str(private / entry_id),
            "requires_supervision": entry_id.endswith("FAIL"),
            "acceptance_check": "server_and_controller_loss" if entry_id.endswith("FAIL") else None,
            "config_sha256": _sha(config_path), "source_config_path": str(template),
            "source_config_sha256": _sha(template)})
    # Each row must resolve against its exact per-entry config, not the last P0/P1 config.
    for entry in entries:
        config_path, data = source_configs[entry["entry_id"]]
        scheduled = entry["scheduled_start"]
        schedule_path = None
        selected_entry = None
        if scheduled:
            row = next(row for row in schedule_rows if row[0] == entry["entry_id"])
            buffer = io.StringIO(newline="")
            writer = csv.writer(buffer)
            writer.writerow(["entry_id", "config_id", "experiment_id", "scheduled_start", "window_label", "priority"])
            writer.writerow(row)
            schedule_path = private / f"{entry['entry_id']}-schedule.csv"
            schedule_path.write_text(buffer.getvalue())
            selected_entry = load_schedule(schedule_path, config_paths={data["config_id"]: config_path}, repository_root=root)[0]
        initialized = initialize_campaign(config_path, root, result, schedule_entry=selected_entry)
        if auxiliary_opt_in:
            azure_reference = next((child for child in initialized.children
                if str(getattr(child.provider, "value", child.provider)) == "azure"), None)
            if azure_reference is None:
                raise ValueError("Azure auxiliary cleanup scope has no initialized Azure parent")
            azure_child = _initialized_azure_child(azure_reference, initialized.campaign_id, root)
            resolved, _source = resolve_campaign(config_path, root, schedule_entry=selected_entry)
            azure_observation = next((observation for observation in resolved.observations
                if str(getattr(observation.provider, "value", observation.provider)) == "azure"), None)
            if azure_observation is None:
                raise ValueError("Azure auxiliary cleanup child has no resolved Azure deployment observation")
            from .contracts.deployment import ProviderDeploymentInput
            azure_deployment = ProviderDeploymentInput.from_observation(azure_observation,
                campaign_id=azure_child.campaign_id, run_id=azure_child.run_id,
                observation_id=azure_child.observation_id, deployment_id=azure_child.deployment_id,
                bootstrap_template=str(bootstrap_path), terraform_directory=str(root / "terraform" / "azure"),
                child_result_path=azure_reference.result_path,
                config_sha256=azure_child.config_provenance.sha256,
                resolved_sha256=azure_child.config_provenance.resolved_snapshot_sha256,
                implementation_git_commit=azure_child.config_provenance.implementation_git_commit,
                design_git_commit=azure_child.config_provenance.design_git_commit)
            azure_cleanup_owners.append(_azure_auxiliary_owner(entry["entry_id"], azure_child,
                azure_deployment, settings["providers"]["azure"]["subscription_id"]))
        parent_path = Path(initialized.parent_manifest_path)
        if not parent_path.is_absolute():
            parent_path = root / parent_path
        if stage == "week":
            if (parent_path.is_symlink() or not parent_path.is_file()
                    or any(parent.is_symlink() for parent in parent_path.parents)):
                raise ValueError("initialized campaign parent must be a regular non-symlink file")
            parent_bytes = parent_path.read_bytes()
            parent_payload = json.loads(parent_bytes)
            if (not isinstance(parent_payload, dict)
                    or parent_payload.get("campaign_id") != initialized.campaign_id):
                raise ValueError("initialized campaign parent does not match its generated campaign identity")
            entry["frozen_parent_manifest_sha256"] = hashlib.sha256(parent_bytes).hexdigest()
            entry["frozen_parent_campaign_id"] = initialized.campaign_id
        if auxiliary_opt_in:
            # Keep the live parent path in runtime/entry identity. The cohort
            # source hash binds a private byte-for-byte initialization snapshot,
            # because normal lifecycle updates rewrite the live manifest.
            snapshot_path = private / entry["entry_id"] / "initialized-parent-manifest.json"
            snapshot_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            snapshot_path.parent.chmod(0o700)
            if parent_path.is_symlink() or not parent_path.is_file() or any(parent.is_symlink() for parent in parent_path.parents):
                raise ValueError("initialized campaign parent must be a regular non-symlink file before snapshot")
            parent_bytes = parent_path.read_bytes()
            write_exclusive(snapshot_path, parent_bytes)
            snapshot_path.chmod(0o600)
            snapshot_sha256 = hashlib.sha256(parent_bytes).hexdigest()
            if _sha(snapshot_path) != snapshot_sha256:
                raise ValueError("initialized campaign parent snapshot hash mismatch")
            azure_parent_snapshots[entry["entry_id"]] = (snapshot_path, snapshot_sha256)
        providers = data["selected_providers"]
        allowance = _allowance(settings, stage, providers, entry_id=entry["entry_id"])
        provider_runtime = {}
        for provider in providers:
            row = copy.deepcopy(settings["providers"][provider])
            row.pop("sources", None)
            sources = {"primary_review_path": None}
            if provider in {"aws", "azure"}:
                sources["expiry_cost_path"] = str(support_paths[provider])
            else:
                handoff = private / entry["entry_id"] / "gcp-cost-handoff.json"
                handoff.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                priced = cost_payload["provider_run_envelope_templates"][data["config_id"]][provider]
                atomic_write_json(handoff, {"source_path": str(cost_path), "source_sha256": _sha(cost_path),
                    "prices_checked_on": cost_payload["prices_checked_on"],
                    "estimated_total_usd": float(sum(Decimal(str(c["amount_usd"])) for c in priced["components"].values())),
                    "units": {"vm_count": 2, "lifetime_seconds": data["admission"]["lifetime_cap_seconds"]}})
                sources.update(workflow_cost_handoff_path=str(handoff), support_cost_path=str(support_paths["gcp"]))
            interfaces = row.pop("diagnostic_interfaces", None)
            if not interfaces or set(interfaces) != {"vm_a", "vm_b"}:
                raise ValueError(f"set providers.{provider}.diagnostic_interfaces from actual VM interface names")
            tf = root / "terraform" / provider
            provider_runtime[provider] = {"options": row, "bootstrap_template": str(bootstrap_path),
                "terraform_directory": str(tf), "sources": sources}
        runtime = {"schema_version": 1, "initialized_campaign_manifest": str(parent_path),
            "ledger": {"path": str(ledger_path), "scope_id": ledger["scope_id"], "initialize_if_missing": True},
                "allowance": allowance,
                "copy_retry_seconds": inputs.get("copy_retry_seconds", 30),
            "access": {"timeouts": settings.get("timeouts", {"ssh_seconds": 30, "command_seconds": 120,
                "cloud_init_seconds": 300, "private_path_seconds": 60, "server_seconds": 60, "transfer_seconds": 300}),
                "readiness": {"poll_interval_seconds": 2, "attempt_ceiling": 150},
                "bootstrap": _bootstrap(settings.get("prebuilt_bundle")), "guest_remote_root": "/var/lib/cnb/work",
                "diagnostic_interfaces": {p: settings["providers"][p]["diagnostic_interfaces"] for p in providers}},
            "providers": provider_runtime, "approval_refs": approvals}
        if stage == "calibration" and settings.get("calibration_plan_authority_source") is not None:
            from .calibration_plan_authority import validate_instruction_source
            source_ref = settings["calibration_plan_authority_source"]
            if not isinstance(source_ref, dict) or set(source_ref) != {"path", "sha256"}:
                raise ValueError("calibration_plan_authority_source must contain exactly path and sha256")
            source_ref = {"path": str(_path(source_ref["path"],
                "calibration_plan_authority_source.path", file=True)), "sha256": source_ref["sha256"]}
            validate_instruction_source(source_ref)
            runtime["calibration_plan_authority_source"] = dict(source_ref)
            runtime["calibration_manual_review_fallback"] = False
        if stage == "day" and settings.get("day_plan_authority_source") is not None:
            from .calibration_plan_authority import validate_day_instruction_source
            source_ref = settings["day_plan_authority_source"]
            if not isinstance(source_ref, dict) or set(source_ref) != {"path", "sha256"}:
                raise ValueError("day_plan_authority_source must contain exactly path and sha256")
            source_ref = {"path": str(_path(source_ref["path"],
                "day_plan_authority_source.path", file=True)), "sha256": source_ref["sha256"]}
            if data["admission"].get("workflow_profile") not in DAY_PROFILES:
                raise ValueError("automatic DAY plan authority requires a registered DAY profile")
            validate_day_instruction_source(source_ref)
            runtime["day_plan_authority_source"] = dict(source_ref)
            runtime["day_manual_review_fallback"] = False
        if data["admission"].get("workflow_profile"):
            runtime.update(workflow_profile=data["admission"]["workflow_profile"],
                provider_registration_timeout_seconds=provider_registration,
                plan_review_admission_path=str(stage_private / "plan-review-admission.lock"))
        if stage in {"day", "acceptance", "calibration", "week"}:
            stage_private = Path(state_root) / stage_id
            runtime["observer"] = {"stage_id": stage_id, "campaign_id": stage_id,
                "entry_id": entry["entry_id"],
                "workspace": runtime["access"]["bootstrap"]["workspace"],
                "state_path": str(stage_private / "observer-aggregate.json"),
                "journal_path": str(stage_private / "campaign-journal.json"),
                "prepared_stage_path": str(stage_private / "prepared-stage.json"),
                "bindings_path": str(stage_private / "observer-bindings.json"),
                "launch_receipt_root": str(stage_private / "observer-launch-receipts")}
        day_profile = data["admission"].get("workflow_profile")
        checkpoint_input = settings.get("stage_inputs", {}).get("day", {}).get("day_checkpoint")
        if day_profile == DAY_27H_PROFILE:
            storage_review = _gate_rows(settings, "day", draft=draft)["size_export_review"].get("fields", {})
            if (storage_review.get("guest_free_evidence_status") != "deferred_until_guest_boot"
                    or storage_review.get("minimum_guest_free_bytes") != 17_381_195_776):
                raise ValueError("diagnostic_day_27h_v1 requires its exact deferred guest-free floor")
            runtime["guest_free_space_preflight"] = {
                "minimum_free_bytes": 17_381_195_776,
                "command_timeout_seconds": 30}
            required_checkpoint = {"cadence_seconds", "maximum_checkpoint_bytes",
                "maximum_source_bytes", "maximum_transfer_seconds",
                "maximum_io_bytes_per_second", "maximum_attempts"}
            if not isinstance(checkpoint_input, dict) or set(checkpoint_input) != required_checkpoint:
                raise ValueError("diagnostic_day_27h_v1 requires exact source-bound off-VM checkpoint settings")
            if (checkpoint_input["cadence_seconds"] != 900
                    or checkpoint_input["maximum_checkpoint_bytes"] != 134217728
                    or checkpoint_input["maximum_source_bytes"] != 2147483648
                    or checkpoint_input["maximum_transfer_seconds"] != 90
                    or checkpoint_input["maximum_attempts"] != 110
                    or type(checkpoint_input["maximum_io_bytes_per_second"]) not in {int, float}
                    or not math.isfinite(checkpoint_input["maximum_io_bytes_per_second"])
                    or checkpoint_input["maximum_io_bytes_per_second"] <= 0):
                raise ValueError("diagnostic_day_27h_v1 checkpoint settings differ from the fixed finite bounds")
            checkpoint_root = stage_private / "day-checkpoints"
            checkpoint_root.mkdir(mode=0o700, parents=True, exist_ok=True)
            if (checkpoint_root.is_symlink() or any(parent.is_symlink() for parent in checkpoint_root.parents)
                    or checkpoint_root.resolve() != checkpoint_root.absolute()):
                raise ValueError("DAY checkpoint scratch must be a real private per-run path")
            runtime["day_checkpoint"] = {"enabled": True,
                "destination_root": str(checkpoint_root), **checkpoint_input}
        elif checkpoint_input is not None:
            raise ValueError("off-VM checkpoint settings are restricted to diagnostic_day_27h_v1")
        if settings.get("archive_sink") is not None:
            runtime["archive_sink"] = copy.deepcopy(settings["archive_sink"])
            if stage in {"day", "week"}:
                review = _gate_rows(settings, stage, draft=draft)["size_export_review"].get("fields", {})
                runtime["archive_sink"]["controller_quota_free_bytes"] = review["controller_quota_free_bytes"]
                runtime["archive_sink"]["controller_quota_evidence_sha256"] = review["controller_quota_evidence_sha256"]
            if stage == "week" and "replay_quota_refresh" in runtime["archive_sink"]:
                runtime["archive_sink"]["replay_quota_refresh"] = _generated_week_replay_quota_scope(
                    runtime["archive_sink"]["replay_quota_refresh"],
                    base_state=Path(settings["state_root"]), base_results=Path(settings["results_root"]),
                    generated_state=stage_private, generated_results=result,
                    repository_root=root, archive_sink=runtime["archive_sink"])
        runtime_path = private / entry["entry_id"] / "runtime.json"
        runtime_path.parent.mkdir(exist_ok=True, mode=0o700)
        atomic_write_json(runtime_path, runtime)
        entry.update(schedule_path=str(schedule_path) if schedule_path else None,
            row_id=entry["entry_id"] if scheduled else None, runtime_config_path=str(runtime_path),
            runtime_config_sha256=_sha(runtime_path),
            cost_inputs_path=str(cost_path), parent_manifest_path=str(parent_path),
            run_ids={str(child.provider): child.run_id for child in initialized.children})
    stage_data = {"stage_id": stage_id, "stage": stage, "controller_session_id": session,
        "status": "DRAFT_UNAPPROVED" if draft else "PREPARED",
        "ledger_path": str(ledger_path), "scope_id": ledger["scope_id"], "state_root": str(state_root),
        "results_root": str(result), "repository_root": str(root), "entries": entries,
        "minimum_free_bytes": int(settings.get("minimum_free_bytes", 0)),
        "operator_log_path": str(Path(state_root) / "campaign.log"),
        "observer_identity": {provider: {key: settings["providers"][provider][key] for key in
            ({"aws": ("account_id",), "azure": ("subscription_id", "tenant_id"),
             "gcp": ("project_id",)}[provider])} for provider in sorted(settings["providers"])},
        "credential_valid_through_utc": settings["credential_refresh"]["valid_through_utc"],
        "approval_refs": approvals, "cost_input_path": str(cost_path),
        "cost_input_sha256": _sha(cost_path),
        "backup_destination": settings.get("backup_destination"), "notification_hook": settings.get("notification_hook")}
    if plan.get("calendar_variant") is not None:
        stage_data["calendar_variant"] = plan["calendar_variant"]
    if stage in {"day", "acceptance", "calibration", "week"}:
        stage_data.update(campaign_id=stage_id,
            observer_bindings_path=str(private / "observer-bindings.json"),
            observer_launch_receipt_root=str(private / "observer-launch-receipts"))
    if stage == "week" and not draft:
        stage_data["dispatch_policy"] = _weekly_dispatch_policy(settings, approvals)
    elif stage == "acceptance":
        if not draft:
            stage_data["dispatch_policy"] = _acceptance_dispatch_policy(settings, approvals)
        normal = [entry for entry in entries if entry["entry_id"] in {"V-S1", "V-S3"}]
        participants = [{"entry_id": entry["entry_id"], "provider": provider, "run_id": run_id}
            for entry in normal for provider, run_id in sorted(entry["run_ids"].items())]
        if len(participants) != 6:
            raise ValueError("paired acceptance measurement barrier requires exactly six initialized normal children")
        barrier = {"schema_version": 1, "barrier_id": f"{stage_id}-normal-measurement-terminal",
            "expected_participants": participants,
            "barrier_root": str(Path(state_root) / stage_id / "measurement-barriers" / "normal-terminal")}
        start_barrier = {"schema_version": 1, "barrier_id": f"{stage_id}-normal-measurement-start",
            "expected_participants": participants,
            "barrier_root": str(Path(state_root) / stage_id / "measurement-barriers" / "normal-start")}
        if inputs.get("workflow_profile") == ACCEPTANCE_PROFILE:
            execution_window = _profile_execution_window(inputs, "acceptance")
            start_barrier.update(start_policy="all_ready", execution_window=execution_window,
                dispatch_window_utc=_profile_dispatch_window(inputs, "acceptance", execution_window),
                ready_window_seconds=600)
        else:
            start_barrier["start_utc"] = _utc(inputs["start_utc"], "acceptance.start_utc").isoformat()
        stage_data["post_measurement_barrier"] = barrier
        stage_data["measurement_start_barrier"] = start_barrier
        if inputs.get("workflow_profile") == ACCEPTANCE_PROFILE:
            stage_data["dispatch_window_utc"] = start_barrier["dispatch_window_utc"]
        for entry in normal:
            runtime_path = Path(entry["runtime_config_path"])
            runtime = json.loads(runtime_path.read_text(encoding="utf-8"))
            runtime["post_measurement_barrier"] = barrier
            runtime["measurement_start_barrier"] = start_barrier
            if inputs.get("workflow_profile") == ACCEPTANCE_PROFILE:
                runtime["dispatch_window_utc"] = start_barrier["dispatch_window_utc"]
            atomic_write_json(runtime_path, runtime)
            entry["runtime_config_sha256"] = _sha(runtime_path)
        for entry in entries:
            if not entry.get("requires_supervision"):
                continue
            declaration = settings.get("stage_inputs", {}).get("acceptance", {}).get("failure_checks", {}).get(entry["entry_id"], {})
            reuse = declaration.get("reuse") if isinstance(declaration, dict) else None
            if reuse is None:
                continue
            if not isinstance(reuse, dict):
                raise ValueError(f"failure_checks.{entry['entry_id']}.reuse must identify a source-bound completed check")
            from .acceptance_review import _failure_review, _runtime_scope_sha256
            source = _path(reuse.get("source"), f"failure_checks.{entry['entry_id']}.reuse.source", file=True)
            source_hash = reuse.get("sha256")
            if not isinstance(source_hash, str) or _sha(source) != source_hash:
                raise ValueError(f"failure_checks.{entry['entry_id']}.reuse source hash differs")
            _failure_review({"path": str(source), "sha256": source_hash}, required_entries={entry["entry_id"]})
            old = yaml.safe_load(source.read_text(encoding="utf-8"))["checks"][entry["entry_id"]]
            identity = old.get("config_identity", {})
            parent = json.loads(Path(entry["parent_manifest_path"]).read_text(encoding="utf-8"))
            if (identity.get("config_sha256") != entry["config_sha256"]
                    or identity.get("source_config_sha256") != entry["source_config_sha256"]
                    or identity.get("runtime_scope_sha256") != _runtime_scope_sha256(entry["runtime_config_path"])
                    or identity.get("implementation_git_commit") != parent.get("implementation_git_commit")):
                raise ValueError(f"reused {entry['entry_id']} failure evidence does not match the exact prepared config/runtime sources")
            entry["reused_failure_check"] = {"source_path": str(source), "source_sha256": source_hash,
                "attempt_id": old["attempt_id"]}
    elif stage == "day":
        entry = entries[0]
        participants = [{"entry_id": entry["entry_id"], "provider": provider, "run_id": run_id}
            for provider, run_id in sorted(entry["run_ids"].items())]
        if entry["entry_id"] != "DAY" or len(participants) != 3:
            raise ValueError("diagnostic-day start barrier requires exactly three initialized provider children")
        start_barrier = {"schema_version": 1, "barrier_id": f"{stage_id}-day-measurement-start",
            "expected_participants": participants,
            "barrier_root": str(Path(state_root) / stage_id / "measurement-barriers" / "day-start")}
        if runtime.get("workflow_profile") in DAY_PROFILES:
            if runtime.get("day_plan_authority_source") is None:
                raise ValueError("26-hour DAY profile requires the exact source-bound automatic plan path")
            execution_window = _profile_execution_window(inputs, "day")
            start_barrier.update(start_policy="independent_ready", execution_window=execution_window,
                dispatch_window_utc=_profile_dispatch_window(inputs, "day", execution_window))
            stage_data["day_plan_authority_source"] = dict(runtime["day_plan_authority_source"])
            stage_data["dispatch_window_utc"] = start_barrier["dispatch_window_utc"]
        else:
            if runtime.get("day_plan_authority_source") is not None:
                raise ValueError("automatic DAY plan authority is limited to the registered DAY profiles")
        if runtime.get("workflow_profile") in DAY_PROFILES:
            stage_data["measurement_start_barrier"] = start_barrier
            runtime_path = Path(entry["runtime_config_path"])
            runtime = json.loads(runtime_path.read_text(encoding="utf-8"))
            runtime["measurement_start_barrier"] = start_barrier
            runtime["dispatch_window_utc"] = start_barrier["dispatch_window_utc"]
            atomic_write_json(runtime_path, runtime)
            entry["runtime_config_sha256"] = _sha(runtime_path)
    elif stage == "calibration":
        entry = entries[0]
        participants = [{"entry_id": entry["entry_id"], "provider": provider, "run_id": run_id}
            for provider, run_id in sorted(entry["run_ids"].items())]
        if len(participants) != 3:
            raise ValueError("calibration start barrier requires exactly three all-cloud children")
        start_barrier = {"schema_version": 1, "barrier_id": f"{stage_id}-calibration-measurement-start",
            "expected_participants": participants,
            "barrier_root": str(Path(state_root) / stage_id / "measurement-barriers" / "calibration-start")}
        if runtime.get("workflow_profile") == CALIBRATION_PROFILE:
            execution_window = _profile_execution_window(inputs, "calibration")
            source_ref = settings.get("calibration_plan_authority_source")
            requested_start_policy = settings.get("stage_inputs", {}).get("calibration", {}).get(
                "start_policy", "independent_ready" if source_ref is not None else "all_ready")
            if requested_start_policy not in {"all_ready", "independent_ready"}:
                raise ValueError("calibration start_policy must be all_ready or independent_ready")
            if requested_start_policy == "independent_ready" and source_ref is None:
                raise ValueError("independent-ready CAL requires the exact source-bound automatic plan authority")
            if source_ref is not None and requested_start_policy != "independent_ready":
                raise ValueError("Source 02 CAL authority requires independent-ready start policy")
            start_barrier.update(start_policy=requested_start_policy, execution_window=execution_window,
                dispatch_window_utc=_profile_dispatch_window(inputs, "calibration", execution_window),
                **({"ready_window_seconds": 600} if requested_start_policy == "all_ready" else {}))
        else:
            start_barrier["start_utc"] = _utc(inputs["start_utc"], "calibration.start_utc").isoformat()
        stage_data["measurement_start_barrier"] = start_barrier
        if runtime.get("calibration_plan_authority_source") is not None:
            stage_data["calibration_plan_authority_source"] = dict(
                runtime["calibration_plan_authority_source"])
        if runtime.get("workflow_profile") == CALIBRATION_PROFILE:
            stage_data["dispatch_window_utc"] = start_barrier["dispatch_window_utc"]
        runtime_path = Path(entry["runtime_config_path"])
        runtime = json.loads(runtime_path.read_text(encoding="utf-8"))
        runtime["measurement_start_barrier"] = start_barrier
        if runtime.get("workflow_profile") == CALIBRATION_PROFILE:
            runtime["dispatch_window_utc"] = start_barrier["dispatch_window_utc"]
        atomic_write_json(runtime_path, runtime)
        entry["runtime_config_sha256"] = _sha(runtime_path)
    if auxiliary_opt_in:
        expected_entries = ({"V-S1", "V-S3"} if stage == "acceptance" else
            {"CAL-S1"} if stage == "calibration" else {"DAY"})
        if {owner["entry_id"] for owner in azure_cleanup_owners} != expected_entries:
            raise ValueError("Azure auxiliary cleanup draft must bind exactly the supported S1/S3, CAL-S1, or DAY owner set")
        cohort_id = f"{stage_id}-azure-shared-cleanup"
        cohort_root = private / "azure-shared-cleanup-state"
        manifest_path = private / "azure-auxiliary-cleanup-scope.json"
        card_path = Path(approvals["azure_shared_cleanup"])
        profile = ("normal_pair" if stage == "acceptance" else
            "calibration_self" if stage == "calibration" else "diagnostic_day_27h")
        watcher_group = "/subscriptions/188a5848-76fb-4d57-8f2a-32c09284d486/resourceGroups/NetworkWatcherRG"
        watcher_id = watcher_group + "/providers/Microsoft.Network/networkWatchers/NetworkWatcher_swedencentral"
        selected_entries = [entry for entry in entries if entry["entry_id"] in expected_entries]
        for entry in selected_entries:
            runtime_path = Path(entry["runtime_config_path"])
            runtime = json.loads(runtime_path.read_text(encoding="utf-8"))
            runtime["azure_auxiliary_cleanup"] = {"schema_version": 1, "cohort_id": cohort_id,
                "state_root": str(cohort_root), "subscription_id": "188a5848-76fb-4d57-8f2a-32c09284d486",
                "region": "swedencentral", "resource_group_id": watcher_group, "watcher_id": watcher_id,
                "profile": profile, "owners": azure_cleanup_owners, "card_path": str(card_path),
                "cohort_manifest_path": str(manifest_path)}
            atomic_write_json(runtime_path, runtime)
            entry["runtime_config_sha256"] = _sha(runtime_path)
        members = []
        for entry, owner in zip(selected_entries, azure_cleanup_owners):
            parent_snapshot_path, parent_snapshot_sha256 = azure_parent_snapshots[entry["entry_id"]]
            members.append({"entry_id": owner["entry_id"], "run_id": owner["run_id"],
                "config_sha256": owner["config_sha256"],
                "runtime_path": entry["runtime_config_path"], "runtime_sha256": entry["runtime_config_sha256"],
                # Existing member fields bind the immutable initialized-parent
                # snapshot. The mutable live path remains in runtime config.
                "parent_manifest_path": str(parent_snapshot_path),
                "parent_manifest_sha256": parent_snapshot_sha256,
                "config_path": entry["config_path"], "source_config_path": entry["source_config_path"],
                "source_config_sha256": entry["source_config_sha256"]})
        scope = {"schema_version": 1, "cohort_id": cohort_id, "profile": profile,
            "subscription_id": "188a5848-76fb-4d57-8f2a-32c09284d486", "region": "swedencentral",
            "resource_group_id": watcher_group, "watcher_id": watcher_id,
            "owners": azure_cleanup_owners, "members": members}
        atomic_write_json(manifest_path, scope)
        stage_data["azure_auxiliary_cleanup_scope"] = {"path": str(manifest_path),
            "sha256": _sha(manifest_path), "card_path": str(card_path)}
    if stage == "acceptance":
        from .failure_waiver import bind_prepared_acceptance, source_waiver
        waiver = source_waiver(settings)
        if waiver is not None:
            normal_entries = [entry for entry in entries if entry["entry_id"] in {"V-S1", "V-S3"}]
            # Bind only after acceptance barriers and other runtime finalization
            # have been written and entry runtime hashes updated.
            stage_data["failure_waiver"] = bind_prepared_acceptance(waiver, normal_entries)
    if draft:
        stage_data["pending_prerequisites"] = [
            f"source-bound approval evidence: {key}" for key in sorted(approvals)]
        stage_data["approval_files_created"] = False
    atomic_write_json(private / "prepared.json", stage_data)
    return stage_data


def activate_prepared_stage(prepared: dict, settings: dict, root: Path, *, preflight) -> dict:
    """Bind genuine approval sources to an existing draft without regenerating entries."""
    if not isinstance(prepared, dict) or prepared.get("status") != "DRAFT_UNAPPROVED":
        raise ValueError("only an explicitly unapproved prepared-stage draft can be activated")
    stage, stage_id = prepared.get("stage"), prepared.get("stage_id")
    if stage not in {"acceptance", "calibration", "day", "week"} or not isinstance(stage_id, str) or not stage_id:
        raise ValueError("prepared draft identity is incomplete")
    entries = prepared.get("entries")
    if not isinstance(entries, list) or not entries:
        raise ValueError("prepared draft has no frozen entries")
    for entry in entries:
        for path_key, digest_key in (("config_path", "config_sha256"), ("source_config_path", "source_config_sha256"),
                                     ("runtime_config_path", "runtime_config_sha256")):
            path = _path(entry.get(path_key), f"prepared {path_key}", file=True)
            if _sha(path) != entry.get(digest_key):
                raise ValueError(f"prepared frozen source changed: {entry.get('entry_id')} {path_key}")
    cost_path = _path(prepared.get("cost_input_path"), "prepared cost input", file=True)
    if _sha(cost_path) != prepared.get("cost_input_sha256"):
        raise ValueError("prepared cost input changed")
    aliases = {entry["config_alias"]: entry["source_config_path"] for entry in entries}
    if stage == "calibration":
        settings["_cal_frozen_stage_id"] = stage_id
    validation_plan = {"stage": stage, "configs": aliases}
    if prepared.get("calendar_variant") is not None:
        validation_plan["calendar_variant"] = prepared["calendar_variant"]
    errors = validate_stage_inputs(validation_plan, settings, Path(root),
        local_preparation=True, draft=False)
    if errors:
        raise ValueError("draft prerequisites remain incomplete: " + "; ".join(errors))
    private = _path(prepared.get("state_root"), "prepared state root") / stage_id
    refs = prepared.get("approval_refs")
    if not isinstance(refs, dict):
        raise ValueError("draft approval destinations are malformed")
    cleanup_scope = prepared.get("azure_auxiliary_cleanup_scope")
    cleanup_path = refs.get("azure_shared_cleanup")
    present = {key for key, value in refs.items() if Path(value).exists() or Path(value).is_symlink()}
    if present - {"azure_shared_cleanup"}:
        raise ValueError("ordinary approval destinations must remain absent until financial preflight succeeds")
    if cleanup_scope is not None:
        scope_path = _path(cleanup_scope.get("path"), "Azure auxiliary cleanup frozen scope", file=True)
        if _sha(scope_path) != cleanup_scope.get("sha256") or cleanup_path != cleanup_scope.get("card_path"):
            raise ValueError("Azure auxiliary cleanup frozen scope or card path changed")
        if "azure_shared_cleanup" not in present:
            raise ValueError("Azure auxiliary cleanup draft needs its separately reviewed approval card before activation")
    elif "azure_shared_cleanup" in refs:
        raise ValueError("Azure auxiliary cleanup approval reference has no frozen cohort scope")
    if not callable(preflight):
        raise ValueError("activation requires a read-only financial preflight callback")
    runtime_configs = {}
    for entry in entries:
        runtime_path = _path(entry.get("runtime_config_path"), "prepared runtime config", file=True)
        if _sha(runtime_path) != entry.get("runtime_config_sha256"):
            raise ValueError(f"prepared frozen runtime changed: {entry.get('entry_id')}")
        from .lifecycle_runtime import load_runtime_config
        runtime_configs[entry["entry_id"]] = load_runtime_config(runtime_path,
            selected_providers=set(entry.get("run_ids", {})), allow_missing_approval_evidence=True)
        if cleanup_scope is not None and not runtime_configs[entry["entry_id"]].get(
                "azure_auxiliary_cleanup", {}).get("authorization"):
            raise PermissionError("Azure auxiliary cleanup approval card is not genuinely approved and source-bound")
    cleanup_source_hashes: dict[str, str] = {}
    if cleanup_scope is not None:
        from .azure_auxiliary_cleanup import authorization_payload
        for runtime in runtime_configs.values():
            spec = runtime["azure_auxiliary_cleanup"]
            payload = authorization_payload(spec, datetime.now(timezone.utc))
            manifest_path = Path(spec["authorization"]["cohort_manifest_path"])
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            paths = [Path(spec["authorization"]["card_path"]), manifest_path,
                Path(payload["decision_source_path"])]
            for member in manifest["members"]:
                paths.extend(Path(member[key]) for key in (
                    "runtime_path", "parent_manifest_path", "config_path", "source_config_path"))
            for path in paths:
                if not path.is_file() or path.is_symlink():
                    raise PermissionError("Azure auxiliary cleanup bound source is unavailable or unsafe")
                cleanup_source_hashes[str(path)] = _sha(path)
    candidate = copy.deepcopy(prepared)
    candidate["status"] = "READY_FOR_ADMISSION"
    candidate["approval_files_created"] = True
    preflight(candidate, runtime_configs=runtime_configs)
    # The callback is read-only; rebind all frozen sources before publishing
    # evidence in case an input changed during validation.
    for entry in entries:
        for path_key, digest_key in (("config_path", "config_sha256"), ("source_config_path", "source_config_sha256"),
                                     ("runtime_config_path", "runtime_config_sha256")):
            path = _path(entry.get(path_key), f"prepared {path_key}", file=True)
            if _sha(path) != entry.get(digest_key):
                raise ValueError(f"prepared frozen source changed during activation: {entry.get('entry_id')} {path_key}")
    if cleanup_scope is not None:
        from .azure_auxiliary_cleanup import authorization_payload
        from .lifecycle_runtime import load_runtime_config
        for entry in entries:
            refreshed = load_runtime_config(Path(entry["runtime_config_path"]),
                selected_providers=set(entry.get("run_ids", {})), allow_missing_approval_evidence=True)
            spec = refreshed.get("azure_auxiliary_cleanup")
            if not isinstance(spec, dict):
                raise PermissionError("Azure auxiliary cleanup runtime binding disappeared during activation")
            authorization_payload(spec, datetime.now(timezone.utc))
        for source, digest in cleanup_source_hashes.items():
            path = Path(source)
            if not path.is_file() or path.is_symlink() or _sha(path) != digest:
                raise PermissionError("Azure auxiliary cleanup approval or bound cohort source changed during activation")
    refs = _write_evidence(private / "approvals", _gate_rows(settings, stage),
        provider_scope(settings["providers"]), settings)
    if cleanup_scope is not None:
        refs["azure_shared_cleanup"] = cleanup_path
    if refs != prepared.get("approval_refs"):
        raise ValueError("activated approval paths differ from preallocated draft references")
    activated = copy.deepcopy(prepared)
    if stage == "week":
        # WEEK drafts omit launch policy until all source-bound gates have
        # passed. Bind the exact paired S1/S3 policy to the activated stage.
        activated["dispatch_policy"] = _weekly_dispatch_policy(settings, refs)
    elif stage == "acceptance":
        activated["dispatch_policy"] = _acceptance_dispatch_policy(settings, refs)
    activated["status"] = "READY_FOR_ADMISSION"
    activated["approval_files_created"] = True
    activated["pending_prerequisites"] = []
    activated["activated_at_utc"] = datetime.now(timezone.utc).isoformat()
    atomic_write_json(private / "prepared.json", activated)
    return activated
