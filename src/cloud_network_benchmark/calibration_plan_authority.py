"""Deterministic saved-plan checks for the source-bound CAL replacement route."""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

AUTHORITY_TYPE = "cal-replacement-saved-plan-v1"
DAY_AUTHORITY_TYPE = "day-diagnostic-saved-plan-v1"
DAY_ENTRY_ID = "DAY"
PLAN_POLICY = "strict-fresh-create-only-v1"
# The public source contains synthetic values in place of private evidence pins.
# Historical evidence still has to satisfy the original digest and identity checks.
SOURCE_SHA256 = "3db04a5bfb45868fa459bf9c69e5e1c083b1f78e82a4ea390b73b30f92a9d1cc"


def _digest(path: Path) -> str:
    if path.is_symlink() or not path.is_file() or any(parent.is_symlink() for parent in path.parents):
        raise ValueError("CAL plan authority source must be a regular non-symlink file")
    return hashlib.sha256(path.read_bytes()).hexdigest()


def validate_instruction_source(source_ref: dict[str, Any]) -> dict[str, Any]:
    """Read the exact instruction-only human Source that enables this route."""
    if not isinstance(source_ref, dict) or set(source_ref) != {"path", "sha256"}:
        raise ValueError("CAL plan authority requires an exact human Source reference")
    path = Path(source_ref["path"])
    if source_ref["sha256"] != SOURCE_SHA256 or _digest(path) != SOURCE_SHA256:
        raise ValueError("CAL plan authority Source 02 is missing or changed")
    try:
        source = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("CAL plan authority Source 02 is unreadable") from exc
    policy = source.get("bounded_operator_interpretation") if isinstance(source, dict) else None
    if (source.get("kind") != "genuine-human-CAL-replacement-automatic-plan-and-independent-start-decision"
            or source.get("does_not_apply_funding_or_launch") is not True
            or not isinstance(policy, dict)
            or policy.get("replacement_paid_CAL_executions") != 1
            or policy.get("same_all_cloud_S1_profile") is not True
            or policy.get("resource_lifetime_seconds") != 5100
            or policy.get("provider_case_max_eur") != "8"
            or policy.get("new_archive_max_eur") != "1.44"
            or policy.get("complete_case_max_eur") != "9.44"
            or policy.get("total_and_cumulative_cash_ceiling_eur") != "1000"
            or policy.get("new_reserve_release_eur") != "0"
            or policy.get("automatic_saved_plan_checks_for_exact_CAL_scope") is not True
            or policy.get("deterministic_saved_plan_checks_required_for_future_launches") is not True
            or policy.get("manual_or_chat_review_fallback_allowed") is not False
            or policy.get("independently_ready_protected_CAL_clouds_may_start") is not True
            or policy.get("prior_CAL09_liabilities_remain_unknown_and_retained") is not True):
        raise ValueError("CAL plan authority Source 02 does not contain the exact bounded decision")
    return source


def validate_day_instruction_source(source_ref: dict[str, Any]) -> dict[str, Any]:
    """Read the exact direct DAY instruction; it grants no funding by itself."""
    if not isinstance(source_ref, dict) or set(source_ref) != {"path", "sha256"}:
        raise ValueError("DAY plan authority requires the pinned direct DAY source")
    from .financial_controls import Source, validate_day_directive_source
    try:
        source = validate_day_directive_source(Source(**source_ref))
    except Exception as exc:
        raise ValueError("DAY plan authority source is missing or changed") from exc
    return source.json()


def build_authority_payload(*, draft: dict[str, Any], stage: dict[str, Any],
        repository_root: Path, source_ref: dict[str, Any]) -> dict[str, Any]:
    """Freeze exact provider roots for the one CAL or bounded DAY parent."""
    from .acceptance_plan_authority import _plan_identity_bindings
    from .campaign_draft import _canonical_digest, _repository_sources, _stage_identity
    from .terraform_plan import source_hash

    day_mode = stage.get("stage") == "day"
    entry_id = DAY_ENTRY_ID if day_mode else "CAL-S1"
    source = (validate_day_instruction_source(source_ref) if day_mode
        else validate_instruction_source(source_ref))
    repository_root = Path(repository_root).resolve(strict=True)
    current_sources = _repository_sources([{"repository_root": str(repository_root)}])
    if draft.get("repository_sources") != current_sources:
        raise ValueError("CAL implementation source differs from the frozen draft")
    expected_stage = "day" if day_mode else "calibration"
    if (stage.get("stage") != expected_stage or len(stage.get("entries", [])) != 1
            or stage["entries"][0].get("entry_id") != entry_id):
        raise ValueError(f"plan authority requires exactly one {entry_id} stage")
    row = stage["entries"][0]
    runtime_path = Path(row["runtime_config_path"])
    runtime = json.loads(runtime_path.read_text(encoding="utf-8"))
    source_key = "day_plan_authority_source" if day_mode else "calibration_plan_authority_source"
    fallback_key = "day_manual_review_fallback" if day_mode else "calibration_manual_review_fallback"
    profile = "all_cloud_calibration_v1"
    if day_mode:
        import yaml
        config = yaml.safe_load(Path(row["config_path"]).read_text(encoding="utf-8"))
        config_profile = config.get("admission", {}).get("workflow_profile")
        profile = config_profile
    if day_mode:
        from .validation_profiles import DAY_PROFILES, PROFILE_SPECS
        if (config_profile not in DAY_PROFILES
                or config.get("config_id") != "exp-001-day"
                or config.get("mode") != "diagnostic_day"
                or config.get("admission", {}).get("lifetime_cap_seconds") != PROFILE_SPECS[config_profile]["cap_seconds"]
                or config.get("admission", {}).get("requires_schedule") is not True
                or draft.get("plan", {}).get("batch_id") != "diagnostic-day-v1"):
            raise ValueError("DAY plan authority requires the exact scheduled EXP-001 profile configuration")
    if (runtime.get("workflow_profile") != profile
            or runtime.get(source_key) != source_ref
            or runtime.get(fallback_key) is not False
            or runtime.get("measurement_start_barrier", {}).get("start_policy") != "independent_ready"):
        raise ValueError(f"{entry_id} runtime is not bound to its exact source and independent-ready profile")
    expected_roots = {"aws": {"safety", "pair"}, "azure": {"expiry", "pair"},
        "gcp": {"protection", "pair"}}
    bindings = _plan_identity_bindings({**row, "entry_id": "CAL-S1" if not day_mode else "DAY"}, runtime)
    providers: dict[str, Any] = {}
    identity_keys = {"aws": "account_id", "azure": "subscription_id", "gcp": "project_id"}
    if set(runtime.get("providers", {})) != set(expected_roots):
        raise ValueError("CAL plan authority requires all three cloud providers")
    for provider, settings in runtime["providers"].items():
        terraform_dir = Path(settings["terraform_directory"]).resolve(strict=True)
        private_state_root = Path(row["private_root"]).resolve(strict=True) / provider
        if provider == "azure":
            run_id = row["run_ids"][provider]
            private_state_root = private_state_root / run_id / f"{run_id}-deployment"
        roots = {}
        if set(bindings[provider]) != expected_roots[provider]:
            raise ValueError("CAL plan authority roots differ from the exact provider protection and VM set")
        for root_name, identity_binding in bindings[provider].items():
            root = terraform_dir / root_name
            roots[root_name] = {"root": str(root), "terraform_source_sha256": source_hash(root),
                "identity_binding": identity_binding}
        providers[provider] = {"identity": settings.get("options", {}).get(identity_keys[provider]),
            "terraform_directory": str(terraform_dir), "private_state_root": str(private_state_root),
            "roots": roots}
    scope_sha = _canonical_digest(_stage_identity(stage))
    schedule_sha = None
    scheduled_start = None
    if row.get("schedule_path"):
        from .scheduling import load_schedule
        import yaml
        schedule_path = Path(row["schedule_path"])
        config_id = yaml.safe_load(Path(row["config_path"]).read_text(encoding="utf-8"))["config_id"]
        matches = [item for item in load_schedule(schedule_path,
            config_paths={config_id: Path(row["config_path"])}, repository_root=repository_root)
            if item.entry_id == row.get("row_id")]
        if len(matches) != 1:
            raise ValueError("DAY plan authority must bind exactly one frozen schedule row")
        schedule_sha = _digest(schedule_path)
        scheduled_start = matches[0].scheduled_start.astimezone(timezone.utc).isoformat()
    if day_mode and (schedule_sha is None or scheduled_start is None
            or runtime.get("workflow_profile") != config_profile):
        raise ValueError("DAY plan authority requires the exact scheduled profiled diagnostic configuration")
    payload = {"schema_version": 1, "authority_type": DAY_AUTHORITY_TYPE if day_mode else AUTHORITY_TYPE,
        "plan_policy_id": PLAN_POLICY, "source_ref": dict(source_ref),
        "source_message_id": source.get("source_message", {}).get("message_id"),
        "workflow_profile": profile, "stage_id": stage["stage_id"], "draft_sha256": draft["draft_sha256"],
        "scope_sha256": scope_sha, "implementation_source_sha256": _canonical_digest(current_sources),
        "repository_root": str(repository_root), "entry_id": entry_id,
        "config_sha256": _digest(Path(row["config_path"])),
        "runtime_sha256": _digest(runtime_path), "schedule_sha256": schedule_sha,
        "scheduled_start": scheduled_start, "providers": providers}
    return payload


def machine_decision(*, authority_ref: dict[str, Any], binding: dict[str, Any],
        variables: dict[str, Any], provider: str, entry_id: str, stage_id: str,
        draft_sha256: str, scope_sha256: str, implementation_source_sha256: str,
        config_sha256: str, runtime_sha256: str, schedule_sha256: str | None,
        scheduled_start: str | None, private_root: Path, now: datetime) -> dict[str, Any]:
    """Approve only a fresh saved plan matching all six frozen CAL child roots."""
    authority_path = Path(authority_ref.get("path", ""))
    authority_sha = authority_ref.get("sha256")
    if _digest(authority_path) != authority_sha:
        raise ValueError("CAL machine plan authority changed before saved-plan admission")
    private = Path(private_root).resolve(strict=True)
    resolved_authority = authority_path.resolve(strict=True)
    if (private not in resolved_authority.parents
            or authority_path.stat().st_mode & 0o777 != 0o600):
        raise ValueError("CAL machine plan authority must remain private to the exact child attempt")
    authority = json.loads(authority_path.read_text(encoding="utf-8"))
    day_mode = authority.get("authority_type") == DAY_AUTHORITY_TYPE
    expected_entry = DAY_ENTRY_ID if day_mode else "CAL-S1"
    (validate_day_instruction_source if day_mode else validate_instruction_source)(authority.get("source_ref"))
    if (not isinstance(authority, dict) or authority.get("schema_version") != 1
            or authority.get("authority_type") != (DAY_AUTHORITY_TYPE if day_mode else AUTHORITY_TYPE)
            or authority.get("plan_policy_id") != PLAN_POLICY
            or authority.get("entry_id") != expected_entry
            or (day_mode and authority.get("workflow_profile") not in {"diagnostic_day_26h_v1", "diagnostic_day_27h_v1"})
            or (not day_mode and authority.get("workflow_profile") != "all_cloud_calibration_v1")
            or authority.get("stage_id") != stage_id
            or authority.get("draft_sha256") != draft_sha256
            or authority.get("scope_sha256") != scope_sha256
            or authority.get("implementation_source_sha256") != implementation_source_sha256
            or authority.get("config_sha256") != config_sha256
            or authority.get("runtime_sha256") != runtime_sha256
            or authority.get("schedule_sha256") != schedule_sha256
            or authority.get("scheduled_start") != scheduled_start):
        raise ValueError("CAL plan authority does not match the frozen stage or lifecycle inputs")
    from .campaign_draft import _canonical_digest, _repository_sources
    repository_root = Path(authority.get("repository_root", "")).resolve(strict=True)
    current_sources = _repository_sources([{"repository_root": str(repository_root)}])
    if _canonical_digest(current_sources) != implementation_source_sha256:
        raise ValueError("CAL implementation sources changed after authority activation")
    providers = authority.get("providers")
    if not isinstance(providers, dict) or set(providers) != {"aws", "azure", "gcp"}:
        raise ValueError("CAL plan authority must bind all three providers")
    root = Path(binding.get("root", ""))
    provider_binding = providers.get(provider)
    if not isinstance(provider_binding, dict) or provider not in {"aws", "azure", "gcp"}:
        raise ValueError("CAL plan authority does not permit this provider")
    root_name = root.name
    expected_roots = {"aws": {"safety", "pair"}, "azure": {"expiry", "pair"},
        "gcp": {"protection", "pair"}}
    roots = provider_binding.get("roots")
    if not isinstance(roots, dict) or set(roots) != expected_roots[provider] or root_name not in roots:
        raise ValueError("CAL plan authority is not bound to exactly the provider protection and VM roots")
    root_binding = roots[root_name]
    if (Path(provider_binding.get("terraform_directory", "")).resolve(strict=True) != root.parent.resolve(strict=True)
            or root_binding.get("root") != str(root)
            or root_binding.get("terraform_source_sha256") != binding.get("source_sha256")):
        raise ValueError("CAL saved plan uses a different provider root or Terraform source")
    action_id = binding.get("action_id")
    if not isinstance(action_id, str):
        raise ValueError("CAL saved plan lacks its exact provider action identity")
    if provider == "aws":
        action_ok = (action_id.startswith("aws-safety-apply-") if root_name == "safety"
            else action_id == "aws-pair-apply")
    elif provider == "azure":
        action_ok = action_id.startswith("azure-")
    else:
        action_ok = action_id == f"gcp-{root_name}-apply"
    if not action_ok:
        raise ValueError("CAL saved plan action identity differs from the exact provider root")
    state = Path(binding.get("state", ""))
    state_root = Path(provider_binding.get("private_state_root", "")).resolve(strict=False)
    if not state.is_absolute() or state_root not in state.resolve(strict=False).parents:
        raise ValueError("CAL saved plan state is outside the exact provider child state root")
    identity = root_binding.get("identity_binding")
    exact = identity.get("exact") if isinstance(identity, dict) else None
    required = identity.get("required") if isinstance(identity, dict) else None
    if not isinstance(exact, dict) or not isinstance(required, list) or set(exact) != set(required):
        raise ValueError("CAL plan authority has incomplete child/resource bindings")
    identity_key = {"aws": "account_id", "azure": "subscription_id", "gcp": "project_id"}[provider]
    if variables.get(identity_key) != provider_binding.get("identity"):
        raise ValueError("CAL Terraform variables target a different provider identity")
    for key, expected in exact.items():
        if key not in variables or type(variables[key]) is not type(expected) or variables[key] != expected:
            raise ValueError(f"CAL Terraform variable {key} differs from the exact child resource binding")
    if provider == "gcp" and root_name == "protection":
        from .acceptance_plan_authority import _utc
        from .validation_profiles import provider_lead_seconds
        from .providers.gcp import SAFETY_LEAD_SECONDS
        lead = provider_lead_seconds(authority["workflow_profile"], "gcp", SAFETY_LEAD_SECONDS)
        if _utc(variables.get("expiry_time")) != _utc(authority_ref["reservation_expires_at"]) - timedelta(seconds=lead):
            raise ValueError("CAL GCP expiry differs from the admitted reservation and provider lead")
    template_paths = identity.get("template_paths")
    if template_paths is not None:
        if provider != "gcp" or root_name != "pair":
            raise ValueError("CAL immutable template bindings are only valid for GCP pair roots")
        from .providers.gcp import GcpProviderDriver
        for key, expected_path in template_paths.items():
            path_value, unique_id = GcpProviderDriver._unique_compute_link(variables.get(key))
            if path_value != expected_path.removeprefix("/compute/v1/") or unique_id is None:
                raise ValueError("CAL GCP plan template link differs from its immutable child binding")
    if entry_id != expected_entry:
        raise ValueError("machine plan authority does not permit another entry")
    return {"decision": "approved", "decision_type": ("day_machine_plan_scope_admission" if day_mode
            else "cal_replacement_machine_plan_scope_admission"),
        "authority_type": authority["authority_type"], "authority_sha256": authority_sha,
        "source_sha256": authority["source_ref"]["sha256"], "stage_id": stage_id,
        "entry_id": entry_id, "provider": provider, "decision_at_utc": now.astimezone(timezone.utc).isoformat(),
        "plan_policy_id": PLAN_POLICY,
        "checked_hashes": {key: binding.get(key) for key in
            ("source_sha256", "state_sha256", "variables_sha256", "plan_sha256", "json_sha256")},
        "action_id": action_id,
        "scope_sha256": scope_sha256, "allowed_scope": binding.get("scope"),
        "state_path": binding.get("state"), "terraform_root": binding.get("root"),
        "denial_reasons": []}
