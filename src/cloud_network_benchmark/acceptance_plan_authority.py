"""Source-bound saved-plan admission for the paired acceptance stage."""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

AUTHORITY_TYPE = "paired-acceptance-saved-plan-v1"
PLAN_POLICY = "strict-fresh-create-only-v1"


def _digest(path: Path) -> str:
    if path.is_symlink() or not path.is_file() or any(parent.is_symlink() for parent in path.parents):
        raise ValueError("acceptance plan authority source must be a regular non-symlink file")
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _utc(value: Any) -> datetime:
    if not isinstance(value, str):
        raise ValueError("acceptance plan authority validity must be an ISO-8601 timestamp")
    stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if stamp.tzinfo is None or stamp.utcoffset() is None:
        raise ValueError("acceptance plan authority validity must include a UTC offset")
    return stamp.astimezone(timezone.utc)


def machine_decision(*, authority_ref: dict[str, Any], binding: dict[str, Any],
        variables: dict[str, Any], provider: str, entry_id: str, stage_id: str,
        draft_sha256: str, scope_sha256: str, implementation_source_sha256: str,
        config_sha256: str, runtime_sha256: str, schedule_sha256: str | None,
        scheduled_start: str | None, private_root: Path, reservation_expires_at: str,
        now: datetime) -> dict[str, Any]:
    """Re-read the human source for one freshly generated, strictly checked plan."""
    path = Path(authority_ref.get("path", ""))
    authority_sha256 = authority_ref.get("sha256")
    if _digest(path) != authority_sha256:
        raise ValueError("acceptance plan authority changed before saved-plan admission")
    authority = json.loads(path.read_text(encoding="utf-8"))
    required = {"schema_version", "authority_type", "approval_status", "authority_id",
        "decision_source_path", "decision_source_sha256", "stage_id", "draft_sha256",
        "scope_sha256", "implementation_source_sha256", "plan_policy_id", "validity_utc", "entries"}
    if (not isinstance(authority, dict) or set(authority) != required
            or authority.get("schema_version") != 1
            or authority.get("authority_type") != AUTHORITY_TYPE
            or authority.get("approval_status") != "approved"
            or authority.get("plan_policy_id") != PLAN_POLICY
            or not isinstance(authority.get("authority_id"), str)
            or not authority["authority_id"].strip()):
        raise ValueError("acceptance plan authority has an unsupported or incomplete schema")
    if (authority["stage_id"] != stage_id or authority["draft_sha256"] != draft_sha256
            or authority["scope_sha256"] != scope_sha256
            or authority["implementation_source_sha256"] != implementation_source_sha256):
        raise ValueError("acceptance plan authority is bound to a different frozen stage or implementation")
    from .campaign_draft import _canonical_digest, _repository_sources
    repository_root = Path(authority_ref.get("repository_root", ""))
    current_source = _canonical_digest(_repository_sources([{"repository_root": str(repository_root)}]))
    if current_source != implementation_source_sha256:
        raise ValueError("acceptance implementation source changed after frozen approval")
    source_path = Path(authority["decision_source_path"])
    if not source_path.is_absolute() or ".." in source_path.parts:
        raise ValueError("acceptance decision source path must be absolute and traversal-free")
    if _digest(source_path) != authority["decision_source_sha256"]:
        raise ValueError("acceptance human decision source is missing or changed")
    source = json.loads(source_path.read_text(encoding="utf-8"))
    if (not isinstance(source, dict) or source.get("decision") != "approved"
            or source.get("authority_id") != authority["authority_id"]
            or source.get("stage_id") != stage_id or source.get("draft_sha256") != draft_sha256
            or source.get("scope_sha256") != scope_sha256
            or source.get("implementation_source_sha256") != implementation_source_sha256):
        raise ValueError("acceptance human decision source does not approve this frozen stage")
    bounds = authority.get("validity_utc")
    if not isinstance(bounds, dict) or set(bounds) != {"not_before_utc", "not_after_utc"}:
        raise ValueError("acceptance plan authority has invalid validity bounds")
    if not (_utc(bounds["not_before_utc"]) <= now.astimezone(timezone.utc)
            <= _utc(bounds["not_after_utc"])):
        raise ValueError("acceptance plan authority is not currently valid")
    if provider not in {"aws", "azure", "gcp"} or entry_id not in {"V-S1", "V-S3"}:
        raise ValueError("acceptance plan authority does not permit this entry or provider")
    entries = authority.get("entries")
    if not isinstance(entries, dict) or set(entries) != {"V-S1", "V-S3"}:
        raise ValueError("acceptance plan authority must bind both S1 and S3 parents")
    required_roots = {"aws": {"safety", "pair"}, "azure": {"expiry", "pair"},
        "gcp": {"protection", "pair"}}
    entry = entries.get(entry_id)
    provider_bindings = entry.get("providers") if isinstance(entry, dict) else None
    if not isinstance(provider_bindings, dict) or set(provider_bindings) != {"aws", "azure", "gcp"}:
        raise ValueError("acceptance plan authority must bind all six provider children")
    for frozen_provider, frozen_binding in provider_bindings.items():
        roots = frozen_binding.get("roots") if isinstance(frozen_binding, dict) else None
        if not isinstance(roots, dict) or set(roots) != required_roots[frozen_provider]:
            raise ValueError("acceptance plan authority must bind all twelve protection and VM roots")
    if (entry.get("config_sha256") != config_sha256
            or entry.get("runtime_sha256") != runtime_sha256
            or entry.get("schedule_sha256") != schedule_sha256
            or entry.get("scheduled_start") != scheduled_start):
        raise ValueError("acceptance lifecycle config, runtime, schedule, or UTC window differs from approval")
    provider_binding = provider_bindings.get(provider)
    if not isinstance(provider_binding, dict):
        raise ValueError("acceptance plan authority does not admit this entry/provider")
    identity_key = {"aws": "account_id", "azure": "subscription_id", "gcp": "project_id"}[provider]
    if variables.get(identity_key) != provider_binding.get("identity"):
        raise ValueError("Terraform variables target a different provider identity")
    root = Path(binding.get("root", ""))
    if (not root.is_absolute() or not root.is_dir() or root.is_symlink()
            or Path(provider_binding.get("terraform_directory", "")).resolve(strict=True) != root.parent.resolve(strict=True)):
        raise ValueError("saved plan uses a different provider Terraform root or source directory")
    roots = provider_binding["roots"]
    root_binding = roots.get(root.name)
    if (not isinstance(root_binding, dict) or root_binding.get("root") != str(root)
            or root_binding.get("terraform_source_sha256") != binding.get("source_sha256")):
        raise ValueError("saved plan root or Terraform source changed after approval")
    state = Path(binding.get("state", ""))
    state_root = Path(provider_binding.get("private_state_root", "")).resolve(strict=False)
    if (not state.is_absolute() or state_root not in state.resolve(strict=False).parents
            or any(parent.is_symlink() for parent in (state, *state.parents))):
        raise ValueError("saved plan state is foreign or outside this provider private state root")
    identity_binding = root_binding.get("identity_binding")
    exact = identity_binding.get("exact") if isinstance(identity_binding, dict) else None
    required_variables = identity_binding.get("required") if isinstance(identity_binding, dict) else None
    if (not isinstance(exact, dict) or not isinstance(required_variables, list)
            or set(exact) != set(required_variables)):
        raise ValueError("acceptance plan authority has incomplete exact variable bindings")
    for key, expected in exact.items():
        if key not in variables or type(variables[key]) is not type(expected) or variables[key] != expected:
            raise ValueError(f"Terraform variable {key} differs from the approved child identity")
    if provider == "gcp" and root.name == "protection":
        lead = identity_binding.get("provider_lead_seconds")
        if type(lead) is not int or lead < 0:
            raise ValueError("GCP protection authority lacks the provider expiry lead")
        expires = _utc(reservation_expires_at)
        expected_trigger = expires - timedelta(seconds=lead)
        if _utc(variables.get("expiry_time")) != expected_trigger:
            raise ValueError("GCP protection expiry differs from the original reservation expiry and provider lead")
    template_paths = identity_binding.get("template_paths")
    if template_paths is not None:
        if provider != "gcp" or root.name != "pair":
            raise ValueError("immutable template bindings are only valid for GCP pair roots")
        from .providers.gcp import GcpProviderDriver
        for key, expected_path in template_paths.items():
            path_value, unique_id = GcpProviderDriver._unique_compute_link(variables.get(key))
            if path_value != expected_path.removeprefix("/compute/v1/") or unique_id is None:
                raise ValueError("GCP plan template link differs from the approved immutable template")
    return {"decision": "approved", "decision_type": "acceptance_machine_plan_scope_admission",
        "authority_id": authority["authority_id"], "authority_sha256": authority_sha256,
        "stage_id": stage_id, "entry_id": entry_id, "provider": provider,
        "decision_at_utc": now.astimezone(timezone.utc).isoformat(), "plan_policy_id": PLAN_POLICY,
        "checked_hashes": {key: binding.get(key) for key in
            ("source_sha256", "state_sha256", "variables_sha256", "plan_sha256", "json_sha256")},
        "scope_sha256": scope_sha256, "allowed_scope": binding.get("scope"),
        "review_window_seconds": binding.get("review_window_seconds"),
        "review_deadline_utc_epoch": binding.get("review_deadline_utc_epoch"),
        "review_published_at_utc_epoch": binding.get("review_published_at_utc_epoch"),
        "denial_reasons": [], "state_path": binding.get("state"),
        "terraform_root": binding.get("root")}


def _plan_identity_bindings(row: dict[str, Any], runtime: dict[str, Any]) -> dict[str, Any]:
    """Build the acceptance-authorized child identities required by each Terraform root."""
    import re
    import yaml

    config = yaml.safe_load(Path(row["config_path"]).read_text(encoding="utf-8"))
    parent = json.loads(Path(row["parent_manifest_path"]).read_text(encoding="utf-8"))
    campaign_id = parent.get("campaign_id")
    if not isinstance(campaign_id, str) or not campaign_id:
        raise ValueError("acceptance parent manifest lacks its frozen campaign identity")
    scenario = ("same_zone" if row.get("entry_id") in {"CAL-S1", "DAY"}
        else {"P0": "same_zone", "P1": "placement_optimization"}[row["priority"]])
    lifetime = config.get("admission", {}).get("lifetime_cap_seconds")
    if type(lifetime) is not int or lifetime <= 0:
        raise ValueError("acceptance config lacks a strict workflow lifetime")
    bindings: dict[str, Any] = {}
    for provider, options in runtime.get("providers", {}).items():
        run_id = row.get("run_ids", {}).get(provider)
        if not isinstance(run_id, str) or not run_id.endswith(f"-{provider}"):
            raise ValueError("acceptance child run identity is missing or mismatched")
        deployment_id = f"{run_id}-deployment"
        provider_config = config.get("provider_configs", {}).get(provider)
        if not isinstance(provider_config, dict):
            raise ValueError("acceptance config lacks the selected provider topology")
        regions = provider_config.get("regions", {})
        zones = provider_config.get("zones", {})
        region_a, region_b = regions.get("vm_a"), regions.get("vm_b")
        zone_a, zone_b = zones.get("vm_a"), zones.get("vm_b")
        if not all(isinstance(value, str) and value for value in (region_a, region_b, zone_a, zone_b)):
            raise ValueError("acceptance config lacks exact provider regions and zones")
        opts = options.get("options", {})
        if provider == "aws":
            original = f"cnb-{run_id}-{deployment_id}"
            namespace = original if len(original) <= 80 else original[:55].rstrip("-._") + "-" + hashlib.sha256(original.encode()).hexdigest()[:24]
            region = region_a
            image = opts.get("ami_ids", {}).get(region)
            if not isinstance(image, str) or not image:
                raise ValueError("acceptance AWS region has no frozen AMI identity")
            pair = {"account_id": opts.get("account_id"), "resource_namespace": namespace,
                "run_id": run_id, "deployment_id": deployment_id, "scenario": scenario,
                "primary_region": region_a, "primary_zone": zone_a,
                "image_id_primary": image,
                "placement_group_name": (provider_config.get("placement", {}).get("name")
                    or f"{namespace}-cluster")}
            safety = {"account_id": opts.get("account_id"), "resource_namespace": namespace,
                "run_id": run_id, "deployment_id": deployment_id, "region": region_a}
            # Match the production tfvars builder: a configured null is
            # normalized to omission, while a concrete boundary is exact.
            if opts.get("expiry_role_permissions_boundary_arn") is not None:
                safety["expiry_role_permissions_boundary_arn"] = opts["expiry_role_permissions_boundary_arn"]
            bindings[provider] = {"safety": {"exact": safety, "required": sorted(safety)},
                "pair": {"exact": pair, "required": sorted(pair)}}
        elif provider == "azure":
            stem = re.sub(r"[^a-z0-9-]", "-", f"cnb-{campaign_id}-{deployment_id}".lower()).strip("-")
            suffix = hashlib.sha256(f"{campaign_id}\0{deployment_id}".encode()).hexdigest()[:8]
            resource_group = stem[:36].rstrip("-") + "-" + suffix
            identity = {"subscription_id": opts.get("subscription_id"),
                "resource_group_name": resource_group, "location": region_a,
                "deployment_id": deployment_id}
            expiry = {**identity, "tenant_id": opts.get("tenant_id")}
            pair = {**identity, "scenario": scenario, "region_a": region_a,
                "region_b": region_b, "zone_a": "1", "zone_b": "1",
                "placement_group_name": provider_config.get("placement", {}).get("name") or "",
                "selected_image": opts.get("selected_image"),
                "private_a": "10.70.0.4",
                "private_b": "10.71.0.4" if scenario == "inter_region" else "10.70.0.5",
                "create_peering": scenario == "inter_region",
                "create_ppg": scenario == "placement_optimization"}
            bindings[provider] = {"expiry": {"exact": expiry, "required": sorted(expiry)},
                "pair": {"exact": pair, "required": sorted(pair)}}
        elif provider == "gcp":
            stem = re.sub(r"[^a-z0-9-]", "-", run_id.lower()).strip("-")[:25]
            stem = re.sub(r"-+", "-", stem).strip("-") or "run"
            namespace = f"gcp-{stem}-{hashlib.sha256(deployment_id.encode()).hexdigest()[:8]}"
            labels = {"cnb-run": hashlib.sha256(run_id.encode()).hexdigest()[:20],
                "cnb-deploy": hashlib.sha256(deployment_id.encode()).hexdigest()[:20]}
            from .providers.gcp import SAFETY_LEAD_SECONDS
            from .validation_profiles import provider_lead_seconds
            lead = provider_lead_seconds(runtime.get("workflow_profile"), "gcp", SAFETY_LEAD_SECONDS)
            protection_exact = {"project_id": opts.get("project_id"), "namespace": namespace,
                "scenario": scenario,
                "placement_policy_name": provider_config.get("placement", {}).get("name") or "",
                "zone_a": zone_a, "zone_b": zone_b,
                "labels": labels, "image_a": opts.get("images", {}).get(region_a),
                "image_b": opts.get("images", {}).get(region_b)}
            pair_exact = {"project_id": opts.get("project_id"),
                "name_a": namespace + "-a", "name_b": namespace + "-b",
                "scenario": scenario, "region_a": region_a, "region_b": region_b,
                "zone_a": zone_a, "zone_b": zone_b}
            bindings[provider] = {"protection": {"exact": protection_exact,
                    "required": sorted(protection_exact), "provider_lead_seconds": lead},
                "pair": {"exact": pair_exact, "required": sorted(pair_exact),
                    "template_paths": {"template_a": f"/compute/v1/projects/{opts.get('project_id')}/global/instanceTemplates/{namespace}-a",
                        "template_b": f"/compute/v1/projects/{opts.get('project_id')}/global/instanceTemplates/{namespace}-b"}}}
        else:
            raise ValueError("acceptance authority encountered an unsupported provider")
    return bindings


def build_authority_payload(*, draft: dict[str, Any], stage: dict[str, Any],
        repository_root: Path, validity_utc: dict[str, str]) -> dict[str, Any]:
    """Produce the exact machine-checked scope for a human decision to review."""
    from .campaign_draft import _canonical_digest, _repository_sources, _stage_identity
    repository_root = Path(repository_root).resolve(strict=True)
    current_sources = _repository_sources([{"repository_root": str(repository_root)}])
    if draft.get("repository_sources") != current_sources:
        raise ValueError("implementation source differs from the source snapshot frozen in the draft")
    source_sha = _canonical_digest(current_sources)
    scope_sha = _canonical_digest(_stage_identity(stage))
    entries = {}
    for row in stage.get("entries", []):
        entry_id = row.get("entry_id")
        if entry_id not in {"V-S1", "V-S3"} or entry_id in entries:
            raise ValueError("acceptance authority producer requires exactly one V-S1 and one V-S3 entry")
        runtime_path = Path(row["runtime_config_path"])
        runtime = json.loads(runtime_path.read_text(encoding="utf-8"))
        bindings = _plan_identity_bindings(row, runtime)
        provider_values = {}
        identity_keys = {"aws": "account_id", "azure": "subscription_id", "gcp": "project_id"}
        for provider, settings in runtime.get("providers", {}).items():
            if provider not in {"aws", "azure", "gcp"}:
                raise ValueError("acceptance authority producer encountered an unsupported provider")
            tf_dir = Path(settings["terraform_directory"]).resolve(strict=True)
            private_root = Path(row["private_root"]).resolve(strict=True) / provider
            if provider == "azure":
                run_id = row.get("run_ids", {}).get(provider)
                deployment_id = f"{run_id}-deployment"
                private_root = private_root / str(run_id) / deployment_id
            roots = {}
            for root_name, identity_binding in bindings[provider].items():
                root = tf_dir / root_name
                roots[root_name] = {"root": str(root), "terraform_source_sha256":
                    __import__("cloud_network_benchmark.terraform_plan", fromlist=["source_hash"]).source_hash(root),
                    "identity_binding": identity_binding}
            provider_values[provider] = {"identity": settings.get("options", {}).get(identity_keys[provider]),
                "terraform_directory": str(tf_dir), "private_state_root": str(private_root), "roots": roots}
        entries[entry_id] = {"config_sha256": _digest(Path(row["config_path"])),
            "runtime_sha256": _digest(runtime_path),
            "schedule_sha256": _digest(Path(row["schedule_path"])) if row.get("schedule_path") else None,
            "scheduled_start": row.get("scheduled_start"), "providers": provider_values}
    if set(entries) != {"V-S1", "V-S3"}:
        raise ValueError("acceptance authority producer requires both S1 and S3 parents")
    if not isinstance(validity_utc, dict) or set(validity_utc) != {"not_before_utc", "not_after_utc"}:
        raise ValueError("authority proposal requires an explicit finite UTC validity window")
    _utc(validity_utc["not_before_utc"])
    _utc(validity_utc["not_after_utc"])
    return {"schema_version": 1, "authority_type": AUTHORITY_TYPE,
        "approval_status": "pending_human_decision", "plan_policy_id": PLAN_POLICY,
        "stage_id": stage["stage_id"], "draft_sha256": draft["draft_sha256"],
        "scope_sha256": scope_sha, "implementation_source_sha256": source_sha,
        "validity_utc": validity_utc, "entries": entries}


def validate_activation_authority(*, path: Path, draft: dict[str, Any], stage: dict[str, Any],
        repository_root: Path) -> dict[str, Any]:
    """Bind an opt-in authority to this exact generated acceptance draft and stage."""
    from .campaign_draft import _canonical_digest, _repository_sources, _stage_identity
    path = Path(path).absolute()
    authority_sha256 = _digest(path)
    authority = json.loads(path.read_text(encoding="utf-8"))
    required = {"schema_version", "authority_type", "approval_status", "authority_id",
        "decision_source_path", "decision_source_sha256", "stage_id", "draft_sha256",
        "scope_sha256", "implementation_source_sha256", "plan_policy_id", "validity_utc", "entries"}
    if (not isinstance(authority, dict) or set(authority) != required
            or authority.get("schema_version") != 1 or authority.get("authority_type") != AUTHORITY_TYPE
            or authority.get("approval_status") != "approved" or authority.get("plan_policy_id") != PLAN_POLICY):
        raise ValueError("acceptance plan authority has an unsupported or incomplete schema")
    scope_sha = _canonical_digest(_stage_identity(stage))
    current_sources = _repository_sources([{"repository_root": str(Path(repository_root).resolve(strict=True))}])
    if draft.get("repository_sources") != current_sources:
        raise ValueError("implementation source differs from the source snapshot frozen in the draft")
    implementation_sha = _canonical_digest(current_sources)
    if (authority.get("stage_id") != stage.get("stage_id")
            or authority.get("draft_sha256") != draft.get("draft_sha256")
            or authority.get("scope_sha256") != scope_sha
            or authority.get("implementation_source_sha256") != implementation_sha):
        raise ValueError("acceptance plan authority does not match the frozen draft, stage, or implementation source")
    source_path = Path(authority["decision_source_path"])
    if not source_path.is_absolute() or ".." in source_path.parts:
        raise ValueError("acceptance decision source path must be absolute and traversal-free")
    if _digest(source_path) != authority["decision_source_sha256"]:
        raise ValueError("acceptance human decision source is missing or changed")
    source = json.loads(source_path.read_text(encoding="utf-8"))
    if (not isinstance(source, dict) or source.get("decision") != "approved"
            or source.get("authority_id") != authority.get("authority_id")
            or source.get("stage_id") != stage.get("stage_id")
            or source.get("draft_sha256") != draft.get("draft_sha256")
            or source.get("scope_sha256") != scope_sha
            or source.get("implementation_source_sha256") != implementation_sha):
        raise ValueError("acceptance human decision source does not approve this exact frozen stage")
    entries = authority.get("entries")
    frozen_entries = {row.get("entry_id"): row for row in stage.get("entries", [])}
    if set(frozen_entries) != {"V-S1", "V-S3"} or not isinstance(entries, dict) or set(entries) != set(frozen_entries):
        raise ValueError("acceptance plan authority must bind exactly the paired S1/S3 parents")
    root_names = {"aws": {"safety", "pair"}, "azure": {"expiry", "pair"}, "gcp": {"protection", "pair"}}
    identity_keys = {"aws": "account_id", "azure": "subscription_id", "gcp": "project_id"}
    for entry_id, entry in frozen_entries.items():
        authority_entry = entries[entry_id]
        artifact_hashes = {
            "config_sha256": _digest(Path(entry["config_path"])),
            "runtime_sha256": _digest(Path(entry["runtime_config_path"])),
            "schedule_sha256": _digest(Path(entry["schedule_path"])) if entry.get("schedule_path") else None,
            "scheduled_start": entry.get("scheduled_start")}
        if any(authority_entry.get(key) != value for key, value in artifact_hashes.items()):
            raise ValueError("acceptance config, runtime, schedule, or UTC window differs from the approved draft")
        runtime = json.loads(Path(entry["runtime_config_path"]).read_text(encoding="utf-8"))
        providers = runtime.get("providers", {})
        authority_providers = authority_entry.get("providers")
        if not isinstance(authority_providers, dict) or set(authority_providers) != set(providers) or set(providers) != {"aws", "azure", "gcp"}:
            raise ValueError("acceptance plan authority must bind all six provider children")
        expected_plan_bindings = _plan_identity_bindings(entry, runtime)
        for provider, settings in providers.items():
            bound = authority_providers[provider]
            tf_dir = Path(settings.get("terraform_directory", "")).resolve(strict=True)
            if (not isinstance(bound, dict) or bound.get("identity") != settings.get("options", {}).get(identity_keys[provider])
                    or Path(bound.get("terraform_directory", "")).resolve(strict=True) != tf_dir):
                raise ValueError("acceptance child provider identity or Terraform directory differs from the frozen runtime")
            expected_private_root = Path(entry["private_root"]).resolve(strict=True) / provider
            if provider == "azure":
                run_id = str(entry.get("run_ids", {}).get(provider))
                expected_private_root = expected_private_root / run_id / f"{run_id}-deployment"
            if Path(bound.get("private_state_root", "")).resolve(strict=False) != expected_private_root:
                raise ValueError("acceptance provider private state root differs from the frozen child")
            roots = bound.get("roots")
            if not isinstance(roots, dict) or set(roots) != root_names[provider]:
                raise ValueError("acceptance plan authority must bind all twelve protection and VM roots")
            for root_name, root_binding in roots.items():
                root = tf_dir / root_name
                from .terraform_plan import source_hash
                required_binding = {"root", "terraform_source_sha256", "identity_binding"}
                if (not isinstance(root_binding, dict)
                        or not required_binding <= set(root_binding)
                        or set(root_binding) - required_binding - {"provider_lead_seconds", "template_paths"}
                        or root_binding.get("root") != str(root)
                        or root_binding.get("terraform_source_sha256") != source_hash(root)
                        or root_binding.get("identity_binding") != expected_plan_bindings[provider][root_name]):
                    raise ValueError("acceptance authority Terraform root, source, or exact variable binding differs from the frozen provider runtime")
    return {"path": str(path), "sha256": authority_sha256,
        "authority_id": authority["authority_id"], "stage_id": stage["stage_id"],
        "draft_sha256": draft["draft_sha256"], "scope_sha256": scope_sha,
        "implementation_source_sha256": implementation_sha,
        "repository_root": str(Path(repository_root).resolve(strict=True))}
