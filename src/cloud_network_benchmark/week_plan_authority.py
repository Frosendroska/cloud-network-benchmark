"""Source-bound authority for the WEEK-only saved-plan machine decision path."""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Mapping


AUTHORITY_TYPE = "paired-week-full-campaign-v2"
PLAN_POLICY = "strict-fresh-create-only-v1"
FINANCIAL_FRESHNESS_POLICY = "week-financial-freshness-provenance-v3"
FROZEN_REVIEWED_WEEK_PRICE_POLICY = "week-frozen-reviewed-cost-v1"
FINANCIAL_FRESHNESS_QUOTE_POLICY = "same-price-values-conservative-fx-v1"
MAX_FINANCIAL_SOURCE_AGE_SECONDS = 86_400
MAX_WEEK_PROJECT_CEILING_EUR = 1_010


def _digest(path: Path) -> str:
    if path.is_symlink() or not path.is_file() or any(parent.is_symlink() for parent in path.parents):
        raise ValueError("WEEK authority source must be a regular non-symlink file")
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _canonical(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
        ensure_ascii=False).encode()).hexdigest()


def _json_pointer(value: Any, pointer: str) -> Any:
    if not isinstance(pointer, str) or not pointer.startswith("/"):
        raise ValueError("financial source mapping requires an absolute JSON pointer")
    current = value
    for raw in pointer[1:].split("/"):
        key = raw.replace("~1", "/").replace("~0", "~")
        if isinstance(current, dict) and key in current:
            current = current[key]
        elif isinstance(current, list) and key.isdecimal() and int(key) < len(current):
            current = current[int(key)]
        else:
            raise ValueError("financial source mapping points to a missing value")
    return current


def _validate_pointer_syntax(pointer: Any) -> None:
    if not isinstance(pointer, str) or not pointer.startswith("/") or "~" in pointer.replace("~0", "").replace("~1", ""):
        raise ValueError("financial source mapping requires a valid absolute JSON pointer")


def _ledger_source_identity(ledger_path: str, scope_id: str) -> str:
    return _canonical({"ledger_path": str(Path(ledger_path).resolve(strict=False)),
        "scope_id": scope_id})


def validate_frozen_reviewed_price_policy(policy: Any, *, authority: Mapping[str, Any],
        card: Any, now: datetime, end: datetime) -> None:
    """Validate the explicit source-reviewed frozen-price WEEK mode; no freshness receipt is minted."""
    from .financial_controls import stamp

    expected = {"policy_id", "review_source", "cost_input_sha256", "reviewed_asof_date",
        "approved_case_eur", "valid_through_utc"}
    source_ref = policy.get("review_source") if isinstance(policy, Mapping) else None
    if (not isinstance(policy, Mapping) or set(policy) != expected
            or policy.get("policy_id") != FROZEN_REVIEWED_WEEK_PRICE_POLICY
            or not isinstance(source_ref, Mapping) or set(source_ref) != {"path", "sha256"}
            or source_ref.get("path") != card.price.path or source_ref.get("sha256") != card.price.sha256
            or policy.get("cost_input_sha256") != authority.get("cost_input_sha256")
            or policy.get("cost_input_sha256") != card.price.sha256
            or policy.get("approved_case_eur") != card.caps.stage_eur
            or policy.get("valid_through_utc") != authority.get("validity_utc", {}).get("not_after_utc")):
        raise ValueError("WEEK frozen reviewed-price policy is not bound to the exact approved card/source")
    decision_path = Path(str(authority.get("decision_source_path", "")))
    if (_digest(decision_path) != authority.get("decision_source_sha256")):
        raise ValueError("WEEK frozen-price human decision source is missing or changed")
    decision = json.loads(decision_path.read_text(encoding="utf-8"))
    if (decision.get("decision") != "approved"
            or decision.get("authority_id") != authority.get("authority_id")
            or decision.get("stage_id") != authority.get("stage_id")
            or decision.get("draft_sha256") != authority.get("draft_sha256")
            or decision.get("financial_freshness_policy") != policy
            or decision.get("week_financial_scope") != authority.get("week_financial_scope")):
        raise ValueError("WEEK frozen-price human decision does not approve this exact source and scope")
    from .admission import load_cost_inputs
    costs = load_cost_inputs(Path(str(source_ref["path"])))
    reviewed = policy.get("reviewed_asof_date")
    if (costs.refresh_required or costs.payload_sha256 != policy["cost_input_sha256"]
            or reviewed != costs.prices_checked_on
            or reviewed != card.price.checked_at.date().isoformat()):
        raise ValueError("WEEK reviewed price source is stale or its as-of date differs from the card")
    through = _utc(policy["valid_through_utc"], "frozen reviewed-price valid_through_utc")
    if (stamp(through) < stamp(end) or stamp(card.valid_until) < stamp(end)
            or stamp(card.price.valid_until) < stamp(end) or stamp(card.fx.valid_until) < stamp(end)):
        raise ValueError("WEEK frozen reviewed-price approval does not cover the complete cleanup horizon")


def _amount_usd_pointers(value: Any, prefix: str = "") -> set[str]:
    found: set[str] = set()
    if isinstance(value, dict):
        if "amount_usd" in value:
            found.add(f"{prefix}/amount_usd")
        for key, child in value.items():
            if key != "amount_usd":
                escaped = str(key).replace("~", "~0").replace("/", "~1")
                found.update(_amount_usd_pointers(child, f"{prefix}/{escaped}"))
    elif isinstance(value, list):
        for index, child in enumerate(value):
            found.update(_amount_usd_pointers(child, f"{prefix}/{index}"))
    return found


def _utc(value: Any, label: str) -> datetime:
    if not isinstance(value, str):
        raise ValueError(f"WEEK authority {label} must be an ISO-8601 UTC timestamp")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"WEEK authority {label} must include a UTC offset")
    return parsed.astimezone(timezone.utc)


def current_implementation_source_sha256(repository_root: Path) -> str:
    from .campaign_draft import _canonical_digest, _repository_sources
    return _canonical_digest(_repository_sources([{"repository_root": str(Path(repository_root).absolute())}]))


def validate_implementation_source(repository_root: Path, expected_sha256: str,
        transition_plan_ref: Mapping[str, Any] | None = None) -> None:
    actual = current_implementation_source_sha256(repository_root)
    if isinstance(expected_sha256, str) and len(expected_sha256) == 64 and actual == expected_sha256:
        return
    if transition_plan_ref is not None:
        from .week_source_transition import validate_transition_plan
        if not isinstance(transition_plan_ref, Mapping) or set(transition_plan_ref) != {"path", "sha256"}:
            raise ValueError("WEEK source-transition plan reference is malformed")
        path = Path(str(transition_plan_ref["path"]))
        if _digest(path) != transition_plan_ref["sha256"]:
            raise ValueError("WEEK source-transition plan changed")
        validate_transition_plan(path, executing_source_sha256=actual,
            expected_original_source_sha256=expected_sha256)
        return
    raise ValueError("WEEK implementation source changed after campaign approval")


def _plan_identity_bindings(row: dict[str, Any], runtime: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Build the WEEK-authorized child identities required by each Terraform root."""
    import re
    import yaml

    config = yaml.safe_load(Path(row["config_path"]).read_text(encoding="utf-8"))
    parent_path = Path(row["parent_manifest_path"])
    current_parent_sha256 = _digest(parent_path)
    parent_sha256 = row.get("frozen_parent_manifest_sha256")
    if parent_sha256 is None:
        parent_sha256 = current_parent_sha256
        row["frozen_parent_manifest_sha256"] = parent_sha256
    elif (not isinstance(parent_sha256, str) or len(parent_sha256) != 64
            or any(char not in "0123456789abcdef" for char in parent_sha256)):
        raise ValueError("WEEK initialized parent manifest has an invalid frozen digest")
    parent = json.loads(parent_path.read_text(encoding="utf-8"))
    campaign_id = parent.get("campaign_id")
    if not isinstance(campaign_id, str) or not campaign_id:
        raise ValueError("WEEK parent manifest lacks its frozen campaign identity")
    frozen_campaign_id = row.get("frozen_parent_campaign_id")
    if frozen_campaign_id is None:
        if current_parent_sha256 != parent_sha256:
            raise ValueError("WEEK cannot capture campaign identity from an already changed parent manifest")
        row["frozen_parent_campaign_id"] = campaign_id
    elif frozen_campaign_id != campaign_id:
        raise ValueError("WEEK parent manifest campaign identity changed after initialization")
    scenario = {"P0": "same_zone", "P1": "placement_optimization"}[row["priority"]]
    lifetime = config.get("admission", {}).get("lifetime_cap_seconds")
    if type(lifetime) is not int or lifetime <= 0:
        raise ValueError("WEEK config lacks a strict workflow lifetime")
    bindings: dict[str, Any] = {}
    for provider, options in runtime.get("providers", {}).items():
        run_id = row.get("run_ids", {}).get(provider)
        if not isinstance(run_id, str) or not run_id.endswith(f"-{provider}"):
            raise ValueError("WEEK child run identity is missing or mismatched")
        deployment_id = f"{run_id}-deployment"
        provider_config = config.get("provider_configs", {}).get(provider)
        if not isinstance(provider_config, dict):
            raise ValueError("WEEK config lacks the selected provider topology")
        regions = provider_config.get("regions", {})
        zones = provider_config.get("zones", {})
        region_a, region_b = regions.get("vm_a"), regions.get("vm_b")
        zone_a, zone_b = zones.get("vm_a"), zones.get("vm_b")
        if not all(isinstance(value, str) and value for value in (region_a, region_b, zone_a, zone_b)):
            raise ValueError("WEEK config lacks exact provider regions and zones")
        opts = options.get("options", {})
        if provider == "aws":
            original = f"cnb-{run_id}-{deployment_id}"
            namespace = original if len(original) <= 80 else original[:55].rstrip("-._") + "-" + hashlib.sha256(original.encode()).hexdigest()[:24]
            region = region_a
            image = opts.get("ami_ids", {}).get(region)
            if not isinstance(image, str) or not image:
                raise ValueError("WEEK AWS region has no frozen AMI identity")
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
            raise ValueError("WEEK authority encountered an unsupported provider")
    return campaign_id, bindings


def _rolling_dec9_scope(stage: dict[str, Any]) -> dict[str, Any]:
    """Strictly bind the one approved rolling calendar; no general override."""
    from datetime import date, timedelta
    from .campaign_inputs import (ROLLING_DEC9_CALENDAR, ROLLING_DEC9_FIRST_DAY,
        ROLLING_DEC9_LIFETIME_CAP_SECONDS, ROLLING_DEC9_WINDOWS)
    if stage.get("calendar_variant") != ROLLING_DEC9_CALENDAR:
        raise ValueError("unsupported WEEK calendar variant")
    import yaml
    plan_ref, settings_ref = stage.get("plan_source"), stage.get("settings_source")
    for label, ref in (("rolling WEEK plan", plan_ref), ("rolling WEEK settings", settings_ref)):
        if (not isinstance(ref, Mapping) or not isinstance(ref.get("path"), str)
                or not Path(ref["path"]).is_absolute() or _digest(Path(ref["path"])) != ref.get("sha256")):
            raise ValueError(f"{label} source is missing or changed")
    plan = yaml.safe_load(Path(plan_ref["path"]).read_text(encoding="utf-8"))
    settings = yaml.safe_load(Path(settings_ref["path"]).read_text(encoding="utf-8"))
    inputs = settings.get("stage_inputs", {}).get("week", {}) if isinstance(settings, Mapping) else {}
    if (not isinstance(plan, Mapping) or plan.get("stage") != "week"
            or plan.get("calendar_variant") != ROLLING_DEC9_CALENDAR
            or inputs.get("first_day_utc") != ROLLING_DEC9_FIRST_DAY
            or inputs.get("windows_utc") != ROLLING_DEC9_WINDOWS
            or inputs.get("workflow_lifetime_cap_seconds") != ROLLING_DEC9_LIFETIME_CAP_SECONDS):
        raise ValueError("rolling WEEK sources do not bind the exact Dec 2-9 calendar")
    approval_refs = settings_ref.get("approval_sources", {})
    approval_ref = approval_refs.get("study_window") if isinstance(approval_refs, Mapping) else None
    if approval_ref is not None and (not isinstance(approval_ref, Mapping)
            or _digest(Path(approval_ref.get("path", ""))) != approval_ref.get("sha256")):
        raise ValueError("rolling WEEK study-window review source is missing or changed")
    if stage.get("status") != "DRAFT_UNAPPROVED" and approval_ref is None:
        raise ValueError("rolling WEEK scope requires its source-bound study-window review")
    declaration = {**settings.get("approvals", {}), **inputs.get("approvals", {})}
    reviewed = declaration.get("study_window", {})
    expected_fields = {"calendar_variant": ROLLING_DEC9_CALENDAR,
        "first_day_utc": ROLLING_DEC9_FIRST_DAY, "last_day_utc": "2026-12-09",
        "windows_utc": ROLLING_DEC9_WINDOWS,
        "workflow_lifetime_cap_seconds": ROLLING_DEC9_LIFETIME_CAP_SECONDS}
    if stage.get("status") != "DRAFT_UNAPPROVED" and (
            reviewed.get("confirmed") is not True or reviewed.get("fields") != expected_fields
            or not isinstance(approval_ref, Mapping)
            or reviewed.get("source") != approval_ref.get("path")):
        raise ValueError("rolling WEEK settings and reviewed study-window source differ")
    entries = stage.get("entries", [])
    expected: dict[str, str] = {}
    first = date.fromisoformat(ROLLING_DEC9_FIRST_DAY)
    for day in range(1, 9):
        bands = (("afternoon", "evening") if day == 1 else
            ("night", "morning") if day == 8 else tuple(ROLLING_DEC9_WINDOWS))
        for band in bands:
            for scenario in ("S1", "S3"):
                expected[f"M-{scenario}-D{day}-{band.upper()}"] = _utc(
                    f"{first + timedelta(days=day - 1)}T{ROLLING_DEC9_WINDOWS[band]}+00:00",
                    "rolling WEEK scheduled_start").isoformat()
    actual = {row.get("entry_id"): row for row in entries if isinstance(row, Mapping)}
    if len(actual) != 56 or set(actual) != set(expected):
        raise ValueError("rolling WEEK must contain the exact 56 future entries, excluding four missed and adding only Dec 9 night/morning")
    for entry_id, expected_start in expected.items():
        row = actual[entry_id]
        if (row.get("scenario") != entry_id[2:4] or row.get("scheduled_start") != expected_start
                or row.get("row_id") != entry_id
                or row.get("priority") != {"S1": "P0", "S3": "P1"}[row.get("scenario")]):
            raise ValueError(f"rolling WEEK entry does not match its exact date/band: {entry_id}")
    return {"calendar_variant": ROLLING_DEC9_CALENDAR,
        "calendar_sources": {"plan": dict(plan_ref), "settings": {"path": settings_ref["path"],
            "sha256": settings_ref["sha256"]}, "study_window_approval": dict(approval_ref)
                if isinstance(approval_ref, Mapping) else None},
        "first_day_utc": ROLLING_DEC9_FIRST_DAY,
        "last_day_utc": "2026-12-09", "windows_utc": dict(ROLLING_DEC9_WINDOWS),
        "workflow_lifetime_cap_seconds": ROLLING_DEC9_LIFETIME_CAP_SECONDS}


def campaign_scope(stage: dict[str, Any]) -> dict[str, Any]:
    """Stable projection of the frozen stage, including every original pair and artifact."""
    if stage.get("stage") != "week" or len(stage.get("entries", [])) != 56:
        raise ValueError("WEEK authority applies only to the complete 56-entry paired campaign")
    entries = []
    import yaml
    workflow_caps: set[int] = set()
    for row in stage["entries"]:
        if (not isinstance(row, dict) or row.get("scenario") not in {"S1", "S3"}
                or row.get("priority") not in {"P0", "P1"}):
            raise ValueError("WEEK authority encountered an out-of-scope entry")
        files = {}
        for field in ("config_path", "source_config_path", "runtime_config_path",
                      "schedule_path", "parent_manifest_path", "cost_inputs_path"):
            value = row.get(field)
            if value is None and field == "schedule_path":
                files[field] = None
                continue
            path = Path(value)
            if field == "parent_manifest_path":
                initial_digest = row.get("frozen_parent_manifest_sha256")
                if initial_digest is None:
                    initial_digest = _digest(path)
                    row["frozen_parent_manifest_sha256"] = initial_digest
                files[field] = {"path": str(path), "sha256": initial_digest}
            else:
                files[field] = {"path": str(path), "sha256": _digest(path)}
        runtime = json.loads(Path(row["runtime_config_path"]).read_text(encoding="utf-8"))
        config = yaml.safe_load(Path(row["config_path"]).read_text(encoding="utf-8"))
        lifetime_cap = config.get("admission", {}).get("lifetime_cap_seconds")
        if type(lifetime_cap) is not int or not 1 <= lifetime_cap <= 21600:
            raise ValueError("WEEK config has an invalid bounded workflow lifetime")
        week_binding = config.get("admission", {}).get("week_workflow_lifetime_cap_seconds")
        if (lifetime_cap == 1200 and week_binding is not None
                or lifetime_cap != 1200 and week_binding != lifetime_cap):
            raise ValueError("WEEK config cap lacks its exact explicit source-bound WEEK marker")
        workflow_caps.add(lifetime_cap)
        campaign_id, plan_identity_bindings = _plan_identity_bindings(row, runtime)
        provider_identities = {}
        for name, settings in runtime.get("providers", {}).items():
            options = settings.get("options", {})
            identity_key = {"aws": "account_id", "azure": "subscription_id", "gcp": "project_id"}[name]
            from .terraform_plan import source_hash
            tf_directory = Path(settings.get("terraform_directory", ""))
            roots = {"aws": ("safety", "pair"), "azure": ("expiry", "pair"),
                "gcp": ("protection", "pair")}[name]
            provider_identities[name] = {"identity": options.get(identity_key),
                "terraform_directory": settings.get("terraform_directory"),
                "terraform_source_sha256": {root: source_hash(tf_directory / root) for root in roots},
                "sources": {key: value for key, value in settings.get("sources", {}).items()
                    if key.endswith("_path")}}
        entries.append({key: row.get(key) for key in (
            "entry_id", "scenario", "priority", "scheduled_start", "launch_at",
            "private_root", "row_id", "run_ids", "config_sha256", "source_config_sha256")}
            | {"campaign_id": campaign_id}
            | {"workflow_lifetime_cap_seconds": lifetime_cap}
            | {"terraform_scenario": {"P0": "same_zone", "P1": "placement_optimization"}[row["priority"]]}
            | {"artifacts": files, "providers": provider_identities,
                "plan_identity_bindings": plan_identity_bindings,
                "implementation_source_sha256": stage.get("implementation_source_sha256")})
    slots: dict[str, list[str]] = {}
    for entry in entries:
        slots.setdefault(str(entry["launch_at"]), []).append(str(entry["entry_id"]))
    if len(slots) != 28 or any(len(pair) != 2 for pair in slots.values()):
        raise ValueError("WEEK authority requires exactly 28 original paired launch slots")
    if len(workflow_caps) != 1:
        raise ValueError("WEEK entries must use one exact workflow lifetime cap")
    ordered_launches = sorted(_utc(value, "launch_at") for value in slots)
    cap_seconds = next(iter(workflow_caps))
    if any((right - left).total_seconds() <= cap_seconds
            for left, right in zip(ordered_launches, ordered_launches[1:])):
        raise ValueError("WEEK workflow lifetime overlaps an adjacent original launch window")
    for pair in slots.values():
        if {next(row["scenario"] for row in entries if row["entry_id"] == item) for item in pair} != {"S1", "S3"}:
            raise ValueError("WEEK authority found a singleton or mismatched cohort slot")
    scope = {
        "stage_id": stage.get("stage_id"),
        "state_root": stage.get("state_root"),
        "results_root": stage.get("results_root"),
        "ledger_path": stage.get("ledger_path"),
        "scope_id": stage.get("scope_id"),
        "observer_identity": stage.get("observer_identity"),
        "workflow_lifetime_cap_seconds": next(iter(workflow_caps)),
        "implementation_source_sha256": stage.get("implementation_source_sha256"),
        "cost_input": {"path": stage.get("cost_input_path"), "sha256": stage.get("cost_input_sha256")},
        "plan_source": stage.get("plan_source"),
        "settings_source": stage.get("settings_source"),
        "entries": entries,
        "slots": {key: sorted(value) for key, value in sorted(slots.items())},
    }
    if stage.get("calendar_variant") is not None:
        scope.update(_rolling_dec9_scope(stage))
    return scope


def validate_campaign_authority(*, path: Path, sha256: str, stage: dict[str, Any],
        draft_sha256: str, financial_source_path: Path,
        financial_source_sha256: str, batch_id: str, now: datetime,
        verify_parent_manifests: bool = True) -> dict[str, Any]:
    """Validate the one approval against the complete frozen campaign before activation."""
    path = Path(path).absolute()
    if _digest(path) != sha256:
        raise ValueError("WEEK authority bytes changed")
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("WEEK authority is unreadable JSON") from exc
    required = {"schema_version", "authority_type", "approval_status", "authority_id",
        "decision_source_path", "decision_source_sha256", "stage_id", "draft_sha256",
        "campaign_scope_sha256", "financial_source_sha256", "cost_input_sha256",
        "validity_utc", "plan_policy_id", "approved_total_cost_eur", "approved_cash_eur",
        "approved_project_ceiling_eur", "workflow_lifetime_cap_seconds", "campaign_entries",
        "week_financial_scope"}
    optional = {"financial_freshness_policy"}
    if (not isinstance(document, dict) or not required <= set(document)
            or set(document) - required - optional):
        raise ValueError("WEEK authority does not match the strict whole-campaign schema")
    if (type(document["schema_version"]) is not int or document["schema_version"] != 2
            or document["authority_type"] != AUTHORITY_TYPE
            or document["approval_status"] != "approved"
            or not isinstance(document["authority_id"], str) or not document["authority_id"].strip()
            or document["plan_policy_id"] != PLAN_POLICY):
        raise ValueError("WEEK authority is absent, rejected, or uses an unsupported policy")
    source = Path(document["decision_source_path"])
    if not source.is_absolute() or ".." in source.parts:
        raise ValueError("WEEK human decision source path must be absolute and traversal-free")
    if _digest(source) != document["decision_source_sha256"]:
        raise ValueError("WEEK human decision source is missing or changed")
    try:
        decision_source = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("WEEK human decision source must be machine-readable JSON") from exc
    if (not isinstance(decision_source, dict) or decision_source.get("decision") != "approved"
            or decision_source.get("authority_id") != document["authority_id"]
            or decision_source.get("stage_id") != document["stage_id"]
            or decision_source.get("draft_sha256") != document["draft_sha256"]
            or decision_source.get("approved_project_ceiling_eur") != document["approved_project_ceiling_eur"]
            or decision_source.get("workflow_lifetime_cap_seconds") != document["workflow_lifetime_cap_seconds"]
            or decision_source.get("financial_freshness_policy") != document.get("financial_freshness_policy")
            or decision_source.get("week_financial_scope") != document["week_financial_scope"]):
        raise ValueError("WEEK human decision source does not approve this frozen campaign")
    try:
        from .financial_controls import FinancialAuthorization, stamp
        card = FinancialAuthorization.model_validate_json(Path(financial_source_path).read_bytes())
    except (OSError, ValueError) as exc:
        raise ValueError("WEEK financial source is unavailable or invalid") from exc
    freshness_policy = document.get("financial_freshness_policy")
    if freshness_policy is None:
        raise ValueError("WEEK machine authority requires an explicit reviewed-price or freshness policy")
    is_frozen_review = (isinstance(freshness_policy, dict)
        and freshness_policy.get("policy_id") == FROZEN_REVIEWED_WEEK_PRICE_POLICY)
    is_dynamic_freshness = (isinstance(freshness_policy, dict)
        and freshness_policy.get("policy_id") == FINANCIAL_FRESHNESS_POLICY)
    if not (is_frozen_review or is_dynamic_freshness):
        raise ValueError("WEEK price policy has an unsupported mode")
    if is_frozen_review and set(freshness_policy) != {"policy_id", "review_source",
            "cost_input_sha256", "reviewed_asof_date", "approved_case_eur", "valid_through_utc"}:
        raise ValueError("WEEK frozen reviewed-price policy is malformed")
    if is_dynamic_freshness:
        expected_policy_keys = {"policy_id", "max_age_seconds", "quote_change_policy", "receipt_directory",
            "price_sources", "price_derivations", "included_components", "fx_source"}
        receipt_directory = freshness_policy.get("receipt_directory") if isinstance(freshness_policy, dict) else None
        if (not isinstance(freshness_policy, dict) or set(freshness_policy) != expected_policy_keys
                or freshness_policy.get("policy_id") != FINANCIAL_FRESHNESS_POLICY
                or freshness_policy.get("max_age_seconds") != MAX_FINANCIAL_SOURCE_AGE_SECONDS
                or freshness_policy.get("quote_change_policy") != FINANCIAL_FRESHNESS_QUOTE_POLICY
                or not isinstance(receipt_directory, str) or not Path(receipt_directory).is_absolute()
                or Path(receipt_directory).is_symlink()):
            raise ValueError("WEEK financial freshness policy is malformed or unsupported")
        price_sources = freshness_policy.get("price_sources")
        if not isinstance(price_sources, list) or not price_sources:
            raise ValueError("WEEK financial freshness policy requires exact price-source mappings")
        seen_urls: set[str] = set()
        mapped_costs: set[str] = set()
        source_mapped_costs: set[str] = set()
        from .week_financial_source_adapters import SourceFetchPolicy, PRICE_FORMATS, ECB_DAILY_URL
        adapter_digest = hashlib.sha256(Path(__import__(
            "cloud_network_benchmark.week_financial_source_adapters", fromlist=["__file__"]).__file__).read_bytes()).hexdigest()
        for source in price_sources:
            source_fields = {"source_format", "source_url", "date_pointer", "mappings", "fetch_limits",
                "parser_id", "parser_sha256"}
            if (not isinstance(source, dict) or set(source) != source_fields
                    or not isinstance(source.get("source_url"), str)
                    or not source["source_url"].startswith("https://")
                    or source.get("source_format") not in PRICE_FORMATS
                    or source.get("parser_id") != "cloud_network_benchmark.week_financial_source_adapters/v1"
                    or source.get("parser_sha256") != adapter_digest
                    or source["source_url"] in seen_urls
                    or not isinstance(source.get("mappings"), list) or not source["mappings"]):
                raise ValueError("WEEK price-source mapping is malformed or duplicated")
            SourceFetchPolicy.from_mapping(source["source_format"], source["source_url"], source["fetch_limits"])
            if source["date_pointer"] is not None:
                _validate_pointer_syntax(source["date_pointer"])
            seen_urls.add(source["source_url"])
            for mapping in source["mappings"]:
                mapping_fields = {"cost_pointer", "source_pointer",
                        "source_currency", "source_currency_pointer", "source_unit",
                        "source_unit_pointer", "quantity", "quantity_unit", "quantity_conversion", "rounding"}
                if isinstance(mapping, dict):
                    mapping_fields |= {"terms"} if "terms" in mapping else {"selector"}
                if (not isinstance(mapping, dict) or set(mapping) != mapping_fields
                        or not isinstance(mapping.get("cost_pointer"), str)
                        or not mapping["cost_pointer"].endswith("/amount_usd")
                        or mapping.get("source_currency") != "USD"
                        or not isinstance(mapping.get("source_unit"), str) or not mapping["source_unit"]
                        or not isinstance(mapping.get("quantity_unit"), str) or not mapping["quantity_unit"]
                        or mapping.get("rounding") not in {"exact", "ceil-0.0001"}
                        or mapping["cost_pointer"] in mapped_costs):
                    raise ValueError("WEEK price-source mapping is incomplete or overlapping")
                if "terms" in mapping:
                    terms = mapping["terms"]
                    term_keys = {"term_id", "source_unit", "quantity", "quantity_unit", "quantity_conversion", "selector"}
                    if not isinstance(terms, list) or len(terms) < 2:
                        raise ValueError("WEEK composite mapping requires at least two source terms")
                    term_ids: set[str] = set()
                    for term in terms:
                        if (not isinstance(term, dict) or set(term) != term_keys
                                or not isinstance(term.get("term_id"), str)
                                or not term["term_id"]
                                or any(char not in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-" for char in term["term_id"])
                                or term["term_id"] in term_ids
                                or not isinstance(term.get("selector"), dict)
                                or not isinstance(term.get("source_unit"), str) or not term["source_unit"]
                                or not isinstance(term.get("quantity_unit"), str) or not term["quantity_unit"]):
                            raise ValueError("WEEK composite source term is malformed or duplicated")
                        term_ids.add(term["term_id"])
                        term_quantity = Decimal(str(term["quantity"]))
                        term_conversion = Decimal(str(term["quantity_conversion"]))
                        if not term_quantity.is_finite() or term_quantity <= 0 or not term_conversion.is_finite() or term_conversion <= 0:
                            raise ValueError("WEEK composite source term quantity and conversion must be finite and positive")
                elif not isinstance(mapping.get("selector"), dict):
                    raise ValueError("WEEK scalar source selector is missing")
                from decimal import Decimal, InvalidOperation
                try:
                    quantity = Decimal(str(mapping["quantity"]))
                    conversion = Decimal(str(mapping["quantity_conversion"]))
                    if not quantity.is_finite() or quantity <= 0 or not conversion.is_finite() or conversion <= 0:
                        raise ValueError
                except (InvalidOperation, TypeError, ValueError) as exc:
                    raise ValueError("WEEK source-price quantity and unit conversion must be finite and positive") from exc
                _validate_pointer_syntax(mapping["cost_pointer"])
                _validate_pointer_syntax(mapping["source_pointer"])
                _validate_pointer_syntax(mapping["source_currency_pointer"])
                _validate_pointer_syntax(mapping["source_unit_pointer"])
                mapped_costs.add(mapping["cost_pointer"])
                source_mapped_costs.add(mapping["cost_pointer"])
        local_derivations = freshness_policy.get("price_derivations")
        if not isinstance(local_derivations, list):
            raise ValueError("WEEK price derivations must be a strict list")
        for derivation in local_derivations:
            if (not isinstance(derivation, dict) or set(derivation) != {
                    "cost_pointer", "basis_cost_pointers", "multiplier", "rounding"}
                    or not isinstance(derivation.get("cost_pointer"), str)
                    or not derivation["cost_pointer"].endswith("/amount_usd")
                    or not isinstance(derivation.get("basis_cost_pointers"), list)
                    or not derivation["basis_cost_pointers"]
                    or derivation.get("rounding") not in {"exact", "ceil-0.0001"}
                    or derivation["cost_pointer"] in mapped_costs):
                raise ValueError("WEEK local price derivation is malformed or overlapping")
            from decimal import Decimal, InvalidOperation
            try:
                multiplier = Decimal(str(derivation["multiplier"]))
                if not multiplier.is_finite() or multiplier < 0:
                    raise ValueError
            except (InvalidOperation, TypeError, ValueError) as exc:
                raise ValueError("WEEK local price derivation multiplier must be finite and nonnegative") from exc
            _validate_pointer_syntax(derivation["cost_pointer"])
            if len(set(derivation["basis_cost_pointers"])) != len(derivation["basis_cost_pointers"]):
                raise ValueError("WEEK local price derivation repeats a frozen cost basis")
            for basis_pointer in derivation["basis_cost_pointers"]:
                _validate_pointer_syntax(basis_pointer)
            mapped_costs.add(derivation["cost_pointer"])
        included_components = freshness_policy.get("included_components")
        if not isinstance(included_components, list):
            raise ValueError("WEEK included components must be an explicit list")
        price_payload = json.loads(card.price.read())
        amount_leaves = _amount_usd_pointers(price_payload)
        provider_run_templates = price_payload.get("provider_run_envelope_templates")
        if not isinstance(provider_run_templates, dict) or not provider_run_templates:
            raise ValueError("WEEK included components require concrete provider-run cost templates")

        def template_component(pointer: Any) -> tuple[str, str, str] | None:
            if not isinstance(pointer, str):
                return None
            parts = pointer[1:].split("/") if pointer.startswith("/") else []
            decoded = [part.replace("~1", "/").replace("~0", "~") for part in parts]
            if (len(decoded) != 6 or decoded[0] != "provider_run_envelope_templates"
                    or decoded[1] not in provider_run_templates or decoded[3] != "components"
                    or decoded[5] != "amount_usd"):
                return None
            return decoded[1], decoded[2], decoded[4]

        for included in included_components:
            included_pointer = included.get("cost_pointer") if isinstance(included, dict) else None
            included_path = template_component(included_pointer)
            if (not isinstance(included, dict) or set(included) != {
                    "cost_pointer", "provider", "reason", "included_in_cost_pointers"}
                    or included.get("provider") != "gcp"
                    or included_path is None
                    or included_path[1:] != ("gcp", "expiry_cleanup_support")
                    or not isinstance(included.get("reason"), str)
                    or not included["reason"].strip() or len(included["reason"]) > 500
                    or included_pointer in mapped_costs
                    or included_pointer not in amount_leaves):
                raise ValueError("WEEK included component declaration is malformed or out of scope")
            basis = included.get("included_in_cost_pointers")
            if (not isinstance(basis, list) or not basis
                    or any(not isinstance(pointer, str) for pointer in basis)
                    or len(set(basis)) != len(basis)
                    or any(pointer not in source_mapped_costs
                        or (basis_path := template_component(pointer)) is None
                        or basis_path[:2] != included_path[:2]
                        or basis_path[2] == "expiry_cleanup_support"
                        or pointer == included_pointer for pointer in basis)):
                raise ValueError("WEEK included GCP support must cite unique source-mapped GCP costs")
            if Decimal(str(_json_pointer(price_payload, included_pointer))) != 0:
                raise ValueError("WEEK included GCP support amount must remain exactly zero")
            mapped_costs.add(included_pointer)
        fx_source = freshness_policy.get("fx_source")
        if (not isinstance(fx_source, dict) or set(fx_source) != {
                "source_format", "source_url", "fetch_limits", "parser_id", "parser_sha256",
                "date_pointer", "rate_pointer", "base_currency_pointer",
                "quote_currency_pointer", "quote_direction", "max_asof_age_seconds"}
                or fx_source.get("source_format") != "ecb_daily_xml_v1"
                or fx_source.get("source_url") != ECB_DAILY_URL
                or fx_source.get("parser_id") != "cloud_network_benchmark.week_financial_source_adapters/v1"
                or fx_source.get("parser_sha256") != adapter_digest
                or not isinstance(fx_source.get("source_url"), str)
                or not fx_source["source_url"].startswith("https://")
                or fx_source.get("quote_direction") not in {"EUR_PER_USD", "USD_PER_EUR"}
                or type(fx_source.get("max_asof_age_seconds")) is not int
                or not 1 <= fx_source["max_asof_age_seconds"] <= 7 * 86_400):
            raise ValueError("WEEK FX source mapping is malformed")
        SourceFetchPolicy.from_mapping(fx_source["source_format"], fx_source["source_url"], fx_source["fetch_limits"])
        _validate_pointer_syntax(fx_source["date_pointer"])
        _validate_pointer_syntax(fx_source["rate_pointer"])
        _validate_pointer_syntax(fx_source["base_currency_pointer"])
        _validate_pointer_syntax(fx_source["quote_currency_pointer"])
        try:
            Path(receipt_directory).resolve(strict=False).relative_to(Path(stage["state_root"]).resolve(strict=True))
        except (ValueError, OSError, KeyError) as exc:
            raise ValueError("WEEK financial receipt directory must be inside the frozen private state root") from exc
    scope = campaign_scope(stage)
    if verify_parent_manifests:
        for row in stage["entries"]:
            if _digest(Path(row["parent_manifest_path"])) != row.get("frozen_parent_manifest_sha256"):
                raise ValueError("WEEK initialized parent manifest changed before activation")
    if document["campaign_entries"] != scope["entries"]:
        raise ValueError("WEEK authority entry, provider, account, config, or private-root scope changed")
    if (type(document["workflow_lifetime_cap_seconds"]) is not int
            or document["workflow_lifetime_cap_seconds"] != scope["workflow_lifetime_cap_seconds"]):
        raise ValueError("WEEK authority does not approve the exact frozen workflow lifetime cap")
    if (document["stage_id"] != stage.get("stage_id")
            or document["draft_sha256"] != draft_sha256
            or document["campaign_scope_sha256"] != _canonical(scope)
            or document["financial_source_sha256"] != financial_source_sha256
            or document["cost_input_sha256"] != stage.get("cost_input_sha256")):
        raise ValueError("WEEK authority differs from the frozen stage, financial source, or cost input")
    from decimal import Decimal
    if (card.stage_id != stage.get("stage_id") or card.batch_id != batch_id or card.currency != "EUR"
            or Decimal(str(document["approved_total_cost_eur"])) != Decimal(card.caps.stage_eur)
            or Decimal(str(document["approved_cash_eur"])) != Decimal(card.caps.personal_cash_eur)
            or isinstance(document["approved_project_ceiling_eur"], bool)
            or Decimal(str(document["approved_project_ceiling_eur"])) != Decimal(card.caps.project_eur)
            or Decimal(str(document["approved_project_ceiling_eur"])) > Decimal(MAX_WEEK_PROJECT_CEILING_EUR)
            or card.financial_policy_amendment is not None):
        raise ValueError("WEEK gross/cash ceilings do not match the exact human financial authorization")
    scope_ref = document["week_financial_scope"]
    scope_fields = {"source", "prior_external_gross_eur", "new_week_archive_eur",
        "external_gross_eur", "provider_stage_total_eur", "case_total_eur", "case_limit_eur"}
    if (not isinstance(scope_ref, dict) or set(scope_ref) != scope_fields
            or card.week_scope_source is None
            or scope_ref.get("source") != card.week_scope_source.model_dump(mode="json")):
        raise ValueError("WEEK authority must bind the card's exact archive and whole-stage scope source")
    try:
        scope_source = card.week_scope_source._json_for_validation()
        payload_fields = {"schema_version", "kind", "stage_id", "batch_id", "scope_id",
            "campaign_scope_sha256", "cost_input_sha256", "external_liabilities_sha256",
            "prior_external_gross_eur", "new_week_archive_eur", "external_gross_eur",
            "provider_stage_costs_eur", "provider_stage_total_eur", "case_total_eur",
            "case_limit_eur", "entry_costs"}
        if (set(scope_source) != payload_fields or scope_source.get("schema_version") != 1
                or scope_source.get("kind") != "week-financial-scope-v1"
                or scope_source.get("stage_id") != stage.get("stage_id")
                or scope_source.get("batch_id") != batch_id
                or scope_source.get("scope_id") != stage.get("scope_id")
                or scope_source.get("campaign_scope_sha256") != _canonical(scope)
                or scope_source.get("cost_input_sha256") != stage.get("cost_input_sha256")
                or scope_source.get("external_liabilities_sha256") != card.external_liabilities.sha256
                or not isinstance(scope_source.get("provider_stage_costs_eur"), dict)
                or set(scope_source["provider_stage_costs_eur"]) != set(card.caps.providers_eur)
                or not isinstance(scope_source.get("entry_costs"), list)
                or len(scope_source["entry_costs"]) != 56):
            raise ValueError("WEEK scope source identity or schema differs from the frozen campaign/card")
        def exact_amount(value: Any) -> Decimal:
            if isinstance(value, bool):
                raise ValueError("boolean is not a monetary amount")
            result = Decimal(str(value))
            if not result.is_finite() or result < 0:
                raise ValueError("WEEK source monetary amount is invalid")
            return result
        prior = exact_amount(scope_source["prior_external_gross_eur"])
        archive = exact_amount(scope_source["new_week_archive_eur"])
        external = exact_amount(scope_source["external_gross_eur"])
        provider_costs = {key: exact_amount(value)
            for key, value in scope_source["provider_stage_costs_eur"].items()}
        provider_total = exact_amount(scope_source["provider_stage_total_eur"])
        case_total = exact_amount(scope_source["case_total_eur"])
        case_limit = exact_amount(scope_source["case_limit_eur"])
        if (external != prior + archive
                or provider_total != sum(provider_costs.values(), Decimal(0))
                or case_total != provider_total + archive
                or case_limit != Decimal(card.caps.stage_eur)
                or case_limit != Decimal(str(document["approved_total_cost_eur"]))
                or case_total > case_limit
                or external != Decimal(card.other_gross_eur)
                or external != Decimal(card.other_personal_cash_eur)):
            raise ValueError("WEEK sourced archive, external liabilities, and all-in case cap do not reconcile")
        if any(exact_amount(scope_ref[key]) != exact_amount(scope_source[key]) for key in (
                "prior_external_gross_eur", "new_week_archive_eur", "external_gross_eur",
                "provider_stage_total_eur", "case_total_eur", "case_limit_eur")):
            raise ValueError("WEEK authority totals differ from the source-bound financial scope")
        if ({row.get("entry_id") for row in scope_source["entry_costs"] if isinstance(row, dict)}
                != {row.get("entry_id") for row in scope["entries"]}):
            raise ValueError("WEEK financial scope does not cover every original entry")
        entry_ids: set[str] = set()
        entry_totals = {provider: Decimal(0) for provider in provider_costs}
        for row in scope_source["entry_costs"]:
            if (not isinstance(row, dict) or set(row) != {"entry_id", "campaign_id", "config_id",
                    "config_sha256", "binding_sha256", "provider_costs_eur"}
                    or not isinstance(row.get("entry_id"), str) or not row["entry_id"]
                    or row["entry_id"] in entry_ids
                    or not isinstance(row.get("campaign_id"), str) or not row["campaign_id"]
                    or not isinstance(row.get("config_id"), str) or not row["config_id"]
                    or not isinstance(row.get("config_sha256"), str)
                    or not re.fullmatch(r"[0-9a-f]{64}", row["config_sha256"])
                    or not isinstance(row.get("binding_sha256"), str)
                    or not re.fullmatch(r"[0-9a-f]{64}", row["binding_sha256"])
                    or not isinstance(row.get("provider_costs_eur"), dict)
                    or set(row["provider_costs_eur"]) != set(provider_costs)):
                raise ValueError("WEEK entry financial scope row is malformed")
            entry_ids.add(row["entry_id"])
            for provider, value in row["provider_costs_eur"].items():
                entry_totals[provider] += exact_amount(value)
        if entry_totals != provider_costs:
            raise ValueError("WEEK entry financial costs do not sum to the frozen provider totals")
    except (AttributeError, ArithmeticError, KeyError, TypeError, ValueError) as exc:
        raise ValueError("WEEK source-bound financial scope is invalid") from exc
    if is_dynamic_freshness:
        if (set(seen_urls) != set(card.price.official_urls)
                or mapped_costs != _amount_usd_pointers(json.loads(card.price.read()))):
            raise ValueError("WEEK price-source mapping does not cover the frozen official sources and every priced amount")
        if freshness_policy["fx_source"]["source_url"] not in card.fx.official_urls:
            raise ValueError("WEEK FX source mapping is outside the frozen official URL allowlist")
        settings_source = scope.get("settings_source")
        if not isinstance(settings_source, dict) or _digest(Path(settings_source.get("path", ""))) != settings_source.get("sha256"):
            raise ValueError("WEEK source settings are missing or changed")
        try:
            import yaml
            settings_payload = yaml.safe_load(Path(settings_source["path"]).read_text(encoding="utf-8"))
        except (OSError, ValueError, yaml.YAMLError) as exc:
            raise ValueError("WEEK source settings cannot be read") from exc
        observed_settings = settings_payload.get("week_financial_observation") if isinstance(settings_payload, dict) else None
        if (not isinstance(observed_settings, dict)
                or observed_settings.get("price_sources") != price_sources
                or observed_settings.get("price_derivations") != local_derivations
                or observed_settings.get("included_components") != included_components
                or observed_settings.get("fx_source") != fx_source):
            raise ValueError("WEEK financial source mapping differs from the frozen settings")
    validity = document["validity_utc"]
    if not isinstance(validity, dict) or set(validity) != {"not_before_utc", "not_after_utc"}:
        raise ValueError("WEEK authority validity window is malformed")
    lower, upper = _utc(validity["not_before_utc"], "not_before_utc"), _utc(validity["not_after_utc"], "not_after_utc")
    if upper <= lower or not (lower <= now.astimezone(timezone.utc) <= upper):
        raise ValueError("WEEK authority is outside its exact approved validity window")
    if lower > min(_utc(row["launch_at"], "launch_at") for row in scope["entries"]):
        raise ValueError("WEEK authority starts after the first original dispatch")
    cleanup_deadlines = [_utc(row["launch_at"], "launch_at")
        + timedelta(seconds=document["workflow_lifetime_cap_seconds"])
        for row in scope["entries"]]
    latest_cleanup = max(cleanup_deadlines)
    if upper < latest_cleanup:
        raise ValueError("WEEK authority expires before the final original cleanup deadline")
    if (stamp(card.external_liabilities.checked_at) > stamp(now)
            or stamp(card.external_liabilities.valid_until) < latest_cleanup):
        raise ValueError("WEEK external-expense declaration must remain valid through final cleanup")
    if is_frozen_review:
        validate_frozen_reviewed_price_policy(freshness_policy, authority=document,
            card=card, now=now, end=latest_cleanup)
    if (isinstance(document["approved_total_cost_eur"], bool)
            or not isinstance(document["approved_total_cost_eur"], (int, float))
            or document["approved_total_cost_eur"] <= 0
            or isinstance(document["approved_cash_eur"], bool)
            or not isinstance(document["approved_cash_eur"], (int, float))
            or document["approved_cash_eur"] <= 0):
        raise ValueError("WEEK authority requires positive numeric gross and cash ceilings")
    return {"document": document, "path": str(path), "sha256": sha256,
        "scope": scope, "scope_sha256": _canonical(scope),
        "financial_source_path": str(Path(financial_source_path).absolute()),
        "financial_source_sha256": financial_source_sha256,
        "approved_project_ceiling_eur": document["approved_project_ceiling_eur"],
        "workflow_lifetime_cap_seconds": document["workflow_lifetime_cap_seconds"],
        "ledger_source_identity": _ledger_source_identity(scope["ledger_path"], scope["scope_id"]),
        "financial_freshness_policy": freshness_policy,
        "validity": {"not_before_utc": lower.isoformat(), "not_after_utc": upper.isoformat()}}




def entry_cleanup_horizon(authority: dict[str, Any], entry_id: str) -> datetime:
    """Use the producer's one canonical frozen slot-horizon calculation."""
    from .week_financial_freshness import _entry_cleanup_horizon
    entries = authority.get("campaign_entries")
    entry = next((row for row in entries if isinstance(row, dict)
        and row.get("entry_id") == entry_id), None) if isinstance(entries, list) else None
    if entry is None:
        raise ValueError("WEEK entry is outside the frozen campaign")
    return _entry_cleanup_horizon(authority, entry)


def _replay_source_observation(*, item: Any, source: dict[str, Any], expected_prefix: str,
        sources_root: Path, now: datetime, is_fx: bool = False) -> tuple[Any, dict[str, Any], datetime]:
    """Verify v3 raw page sidecars and independently replay their pinned parser."""
    from .week_financial_source_adapters import (FetchedSourcePage, SourceFetchPolicy,
        parse_fx_source, parse_price_source_pages)
    from .week_financial_freshness import PublicResponse
    from .financial_controls import stamp

    base_fields = {"source_url", "source_format", "fetch_policy_sha256", "parser_id", "parser_sha256",
        "document_path", "document_sha256", "selection_evidence", "pages", "observed_at", "date_basis"}
    required = base_fields | ({"rate_basis"} if is_fx else set())
    if not isinstance(item, dict) or set(item) != required:
        raise ValueError("WEEK v3 source observation has an unsupported schema")
    if (item.get("source_url") != source.get("source_url")
            or item.get("source_format") != source.get("source_format")
            or item.get("parser_id") != source.get("parser_id")
            or item.get("parser_sha256") != source.get("parser_sha256")
            or item.get("parser_sha256") != hashlib.sha256(Path(__import__(
                "cloud_network_benchmark.week_financial_source_adapters", fromlist=["__file__"]).__file__).read_bytes()).hexdigest()
            or not isinstance(item.get("fetch_policy_sha256"), str)):
        raise ValueError("WEEK source parser identity differs from the frozen source policy")
    fetch_policy = SourceFetchPolicy.from_mapping(source["source_format"], source["source_url"], source["fetch_limits"])
    policy_digest = hashlib.sha256((json.dumps({"source_format": source["source_format"],
        "source_url": source["source_url"], "fetch_limits": source["fetch_limits"],
        "parser_id": source["parser_id"], "parser_sha256": source["parser_sha256"]},
        sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n").encode()).hexdigest()
    if item["fetch_policy_sha256"] != policy_digest:
        raise ValueError("WEEK fetch policy digest differs from its frozen source policy")
    expected_document_path = sources_root / f"{expected_prefix}.document.json"
    document_path = Path(item["document_path"]).absolute()
    if (document_path != expected_document_path.absolute() or document_path.is_symlink()
            or any(parent.is_symlink() for parent in document_path.parents)
            or _digest(document_path) != item["document_sha256"]):
        raise ValueError("WEEK parsed document sidecar path or digest changed")
    try:
        document = json.loads(document_path.read_text(encoding="utf-8"), parse_float=Decimal,
            parse_int=Decimal, parse_constant=lambda value: (_ for _ in ()).throw(ValueError(value)))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise ValueError("WEEK parsed document sidecar is invalid") from exc
    if not isinstance(document, dict) or not isinstance(item["selection_evidence"], list):
        raise ValueError("WEEK parsed document or selection evidence is malformed")
    refs = item["pages"]
    if not isinstance(refs, list) or not 1 <= len(refs) <= fetch_policy.max_pages:
        raise ValueError("WEEK raw page evidence count is outside its frozen bound")
    pages = []
    observed_times = []
    total_bytes = 0
    for index, ref in enumerate(refs):
        if not isinstance(ref, dict) or set(ref) != {"requested_url", "final_url", "status",
                "response_path", "response_sha256", "response_bytes", "observed_at", "headers"}:
            raise ValueError("WEEK raw page evidence has an unsupported schema")
        expected_page = sources_root / f"{expected_prefix}.page-{index}.raw"
        raw_path = Path(ref["response_path"]).absolute()
        if (raw_path != expected_page.absolute() or raw_path.is_symlink()
                or any(parent.is_symlink() for parent in raw_path.parents)):
            raise ValueError("WEEK raw page sidecar path is outside its exact source entry")
        raw = raw_path.read_bytes()
        if (not raw or len(raw) != ref["response_bytes"]
                or len(raw) > fetch_policy.max_response_bytes
                or hashlib.sha256(raw).hexdigest() != ref["response_sha256"]
                or ref["status"] != 200 or ref["requested_url"] != ref["final_url"]):
            raise ValueError("WEEK raw page status, size, URL, or digest changed")
        total_bytes += len(raw)
        if total_bytes > fetch_policy.max_total_bytes:
            raise ValueError("WEEK raw pages exceed the frozen total evidence budget")
        allowed_headers = {"date", "etag", "content-type", "last-modified"}
        if (not isinstance(ref["headers"], dict)
                or any(not isinstance(key, str) or key.lower() not in allowed_headers
                    or not isinstance(value, str) for key, value in ref["headers"].items())):
            raise ValueError("WEEK retained source headers contain unsupported or sensitive metadata")
        content_type = next((value for key, value in ref["headers"].items()
            if key.lower() == "content-type"), "").split(";", 1)[0].strip().lower()
        expected_content_types = {"application/xml", "text/xml"} if is_fx else {"application/json"}
        if content_type not in expected_content_types:
            raise ValueError("WEEK source page content type differs from its frozen format")
        if ref["requested_url"] != source["source_url"] and fetch_policy.source_format not in {
                "azure_retail_v1", "gcp_billing_sku_v1"}:
            raise ValueError("WEEK nonpaginated source URL differs from its frozen endpoint")
        observed = _utc(ref["observed_at"], "source page observed_at")
        age = stamp(now) - stamp(observed)
        if age < timedelta(0) or age.total_seconds() > MAX_FINANCIAL_SOURCE_AGE_SECONDS:
            raise ValueError("WEEK raw source page is stale or future-dated")
        observed_times.append(observed)
        pages.append(FetchedSourcePage(requested_url=ref["requested_url"], final_url=ref["final_url"],
            status=ref["status"], body=raw, sha256=ref["response_sha256"], observed_at=observed,
            headers=ref["headers"]))
    observed_at = max(observed_times)
    if _utc(item["observed_at"], "source observation observed_at") != observed_at:
        raise ValueError("WEEK source observation time differs from the latest retained page")
    if is_fx:
        if len(pages) != 1:
            raise ValueError("ECB source must contain exactly one raw page")
        parsed = parse_fx_source(source["source_format"], pages[0].body,
            date_pointer=source["date_pointer"], rate_pointer=source["rate_pointer"],
            base_currency_pointer=source["base_currency_pointer"],
            quote_currency_pointer=source["quote_currency_pointer"],
            expected_base_currency="EUR", expected_quote_currency="USD",
            source_fetch_policy=fetch_policy)
    else:
        parsed = parse_price_source_pages(source["source_format"], pages, source["mappings"],
            observed_at=observed_at, date_pointer=source["date_pointer"],
            source_url=source["source_url"], source_fetch_policy=fetch_policy)
    if (parsed.document != document
            or [dict(row) for row in parsed.selection_evidence] != item["selection_evidence"]):
        raise ValueError("WEEK parser replay differs from retained document or per-term selection evidence")
    response = PublicResponse(final_url=source["source_url"], body=document_path.read_bytes(),
        document=document, source_format=source["source_format"], pages=tuple(pages),
        selection_evidence=tuple(item["selection_evidence"]),
        fetch_policy_sha256=item["fetch_policy_sha256"], parser_id=item["parser_id"],
        parser_sha256=item["parser_sha256"])
    return response, document, observed_at


def validate_financial_freshness_receipt(*, receipt_path: Path, receipt_sha256: str,
        authority_ref: dict[str, Any], entry_id: str, now: datetime, end: datetime) -> dict[str, Any]:
    """Validate a WEEK v3 receipt against replayed raw pages and frozen ledger prefix."""
    from decimal import Decimal, InvalidOperation
    from .financial_controls import CheckedSource, FinancialAuthorization, FxQuote, stamp, digest
    from .admission import load_cost_inputs
    from .week_financial_freshness import (FinancialFreshnessBlocked, PublicResponse,
        _normalize_price, _normalize_fx)

    policy = authority_ref.get("financial_freshness_policy")
    if (not isinstance(policy, dict) or set(policy) != {
            "policy_id", "max_age_seconds", "quote_change_policy", "receipt_directory",
            "price_sources", "price_derivations", "included_components", "fx_source"}
            or policy.get("policy_id") != FINANCIAL_FRESHNESS_POLICY
            or policy.get("max_age_seconds") != MAX_FINANCIAL_SOURCE_AGE_SECONDS
            or policy.get("quote_change_policy") != FINANCIAL_FRESHNESS_QUOTE_POLICY):
        raise ValueError("WEEK authority does not permit financial freshness v3 receipts")
    path = Path(receipt_path).absolute()
    receipt_directory = Path(policy["receipt_directory"]).absolute()
    if (path != receipt_directory / f"{entry_id}.json"
            or path.is_symlink() or any(parent.is_symlink() for parent in path.parents)):
        raise ValueError("WEEK freshness receipt is outside its preauthorized entry path")
    authority_path = Path(authority_ref.get("path", "")).absolute()
    if _digest(authority_path) != authority_ref.get("sha256"):
        raise ValueError("WEEK authority changed before financial freshness admission")
    authority = json.loads(authority_path.read_text(encoding="utf-8"))
    if (authority.get("authority_type") != AUTHORITY_TYPE or authority.get("schema_version") != 2
            or authority.get("approved_project_ceiling_eur") != authority_ref.get("approved_project_ceiling_eur")
            or authority.get("workflow_lifetime_cap_seconds") != authority_ref.get("workflow_lifetime_cap_seconds")
            or Decimal(str(authority.get("approved_project_ceiling_eur", 0))) > MAX_WEEK_PROJECT_CEILING_EUR):
        raise ValueError("WEEK authority lacks the typed project ceiling for this machine admission")
    campaign_entry = next((row for row in authority.get("campaign_entries", [])
        if isinstance(row, dict) and row.get("entry_id") == entry_id), None)
    if (authority.get("financial_freshness_policy") != policy
            or authority.get("stage_id") != authority_ref.get("stage_id")
            or authority.get("draft_sha256") != authority_ref.get("draft_sha256")
            or authority.get("campaign_scope_sha256") != authority_ref.get("campaign_scope_sha256")
            or authority.get("financial_source_sha256") != authority_ref.get("financial_source_sha256")
            or authority.get("cost_input_sha256") != authority_ref.get("cost_input_sha256")
            or authority.get("approved_project_ceiling_eur") != authority_ref.get("approved_project_ceiling_eur")
            or authority.get("workflow_lifetime_cap_seconds") != authority_ref.get("workflow_lifetime_cap_seconds")
            or campaign_entry is None):
        raise ValueError("WEEK authority does not authorize this receipt or original entry")
    if stamp(end) > stamp(entry_cleanup_horizon(authority, entry_id)):
        raise ValueError("WEEK reservation expiry exceeds the original slot cleanup horizon")
    decision_path = Path(authority.get("decision_source_path", ""))
    if (_digest(decision_path) != authority.get("decision_source_sha256")):
        raise ValueError("WEEK approval source changed before financial freshness admission")
    decision = json.loads(decision_path.read_text(encoding="utf-8"))
    if (decision.get("decision") != "approved"
            or decision.get("authority_id") != authority.get("authority_id")
            or decision.get("stage_id") != authority.get("stage_id")
            or decision.get("draft_sha256") != authority.get("draft_sha256")
            or decision.get("approved_project_ceiling_eur") != authority.get("approved_project_ceiling_eur")
            or decision.get("workflow_lifetime_cap_seconds") != authority.get("workflow_lifetime_cap_seconds")
            or decision.get("financial_freshness_policy") != policy
            or decision.get("week_financial_scope") != authority.get("week_financial_scope")):
        raise ValueError("WEEK approval source does not authorize financial freshness receipts")
    if _digest(path) != receipt_sha256:
        raise ValueError("WEEK financial freshness receipt bytes changed")
    try:
        receipt = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("WEEK financial freshness receipt is unreadable") from exc
    expected = {"schema_version", "receipt_type", "authority_sha256", "stage_id",
        "campaign_scope_sha256", "draft_sha256", "entry_id", "financial_source_sha256",
        "cost_input_sha256", "campaign_entry_scope_sha256", "provider_identities",
        "price", "fx", "external_liabilities", "fx_card_fee_rate", "fixed_fees_eur",
        "observations", "shared_history_snapshot"}
    if not isinstance(receipt, dict) or set(receipt) != expected:
        raise ValueError("WEEK financial freshness receipt has an unsupported schema")
    if (type(receipt["schema_version"]) is not int or receipt["schema_version"] != 3
            or receipt["receipt_type"] != "week-financial-freshness-v3"
            or receipt["authority_sha256"] != authority_ref.get("sha256")
            or receipt["stage_id"] != authority_ref.get("stage_id")
            or receipt["campaign_scope_sha256"] != authority_ref.get("campaign_scope_sha256")
            or receipt["draft_sha256"] != authority_ref.get("draft_sha256")
            or entry_id != authority_ref.get("entry_id") or receipt["entry_id"] != entry_id
            or receipt["financial_source_sha256"] != authority_ref.get("financial_source_sha256")
            or receipt["cost_input_sha256"] != authority_ref.get("cost_input_sha256")
            or receipt["campaign_entry_scope_sha256"] != _canonical(campaign_entry)
            or receipt["provider_identities"] != {provider: row.get("identity")
                for provider, row in campaign_entry.get("providers", {}).items()}):
        raise ValueError("WEEK freshness receipt differs from the frozen campaign entry or source")
    try:
        base = FinancialAuthorization.model_validate_json(Path(
            authority_ref["financial_source_path"]).read_bytes())
        if (base.shared_history_snapshot is None
                or Decimal(str(authority["approved_project_ceiling_eur"])) != Decimal(base.caps.project_eur)
                or base.financial_policy_amendment is not None
                or base.week_scope_source is None):
            raise ValueError("WEEK card lacks the exact typed project ceiling or frozen history")
        scope_ref = authority.get("week_financial_scope")
        if (not isinstance(scope_ref, dict)
                or scope_ref.get("source") != base.week_scope_source.model_dump(mode="json")):
            raise ValueError("WEEK financial scope source differs from the authority's paid card")
        scope_doc = base.week_scope_source._json_for_validation()
        scope_amount = lambda key: Decimal(str(scope_doc[key]))
        if (scope_doc.get("kind") != "week-financial-scope-v1"
                or scope_doc.get("schema_version") != 1
                or scope_doc.get("stage_id") != authority.get("stage_id")
                or scope_doc.get("scope_id") != base.ledger_scope_id
                or scope_doc.get("batch_id") != base.batch_id
                or scope_doc.get("external_liabilities_sha256") != base.external_liabilities.sha256
                or scope_amount("external_gross_eur") != scope_amount("prior_external_gross_eur")
                    + scope_amount("new_week_archive_eur")
                or scope_amount("external_gross_eur") != Decimal(base.other_gross_eur)
                or scope_amount("external_gross_eur") != Decimal(base.other_personal_cash_eur)
                or scope_amount("provider_stage_total_eur") != sum(
                    (Decimal(str(value)) for value in scope_doc["provider_stage_costs_eur"].values()), Decimal(0))
                or scope_amount("case_total_eur") != scope_amount("provider_stage_total_eur")
                    + scope_amount("new_week_archive_eur")
                or scope_amount("case_limit_eur") != Decimal(base.caps.stage_eur)
                or scope_amount("case_limit_eur") != Decimal(str(authority["approved_total_cost_eur"]))
                or scope_amount("case_total_eur") > scope_amount("case_limit_eur")):
            raise ValueError("WEEK financial scope totals do not reconcile to the approved card")
        price = CheckedSource.model_validate(receipt["price"])
        fx = FxQuote.model_validate(receipt["fx"])
        external = CheckedSource.model_validate(receipt["external_liabilities"])
        if (external.model_dump(mode="json") != base.external_liabilities.model_dump(mode="json")
                or stamp(external.checked_at) > stamp(now) or stamp(external.valid_until) < stamp(end)):
            raise ValueError("WEEK external-expense declaration is absent, changed, or expired")
        base_costs = load_cost_inputs(Path(base.price.path))
        fresh_costs = load_cost_inputs(Path(price.path))
        if (base_costs.refresh_required or fresh_costs.refresh_required
                or base_costs.source_scope != fresh_costs.source_scope
                or base_costs.cost_input_id != fresh_costs.cost_input_id):
            raise ValueError("WEEK refreshed cost source is stale or has a different source scope")
        base_price = json.loads(base.price.read())
        fresh_price = json.loads(price.read())
        base_fx = json.loads(base.fx.read())
        fresh_fx = json.loads(fx.read())
        if (price.official_urls != base.price.official_urls
                or any(getattr(base.fx, name) != getattr(fx, name) for name in
                    ("currency", "budget_currency", "conservative_eur_per_unit", "official_urls"))
                or receipt["fx_card_fee_rate"] != base.fx_card_fee_rate
                or receipt["fixed_fees_eur"] != base.fixed_fees_eur):
            raise ValueError("WEEK freshness receipt changes frozen prices, FX, fees, or liability scope")
        if fx.official_urls != base.fx.official_urls:
            raise ValueError("WEEK FX source URLs differ from the frozen card")

        observations = receipt["observations"]
        if not isinstance(observations, dict) or set(observations) != {"price", "fx", "external_liabilities"}:
            raise ValueError("WEEK source observations are missing or malformed")
        sources_root = receipt_directory / "sources" / entry_id
        if (Path(policy["receipt_directory"]).is_symlink()
                or any(parent.is_symlink() for parent in sources_root.parents)
                or sources_root.is_symlink()):
            raise ValueError("WEEK observation directory contains a symlink")

        def read_observation(item: Any, *, name: str, expected_path: Path,
                required_fields: set[str]) -> tuple[dict[str, Any], datetime]:
            if not isinstance(item, dict) or set(item) != required_fields:
                raise ValueError(f"WEEK {name} observation has an unsupported schema")
            response_path = Path(item.get("response_path", "")).absolute()
            if (response_path != expected_path.absolute() or response_path.is_symlink()
                    or any(parent.is_symlink() for parent in response_path.parents)
                    or _digest(response_path) != item.get("response_sha256")):
                raise ValueError(f"WEEK {name} raw response path or digest changed")
            observed = _utc(item.get("observed_at"), f"{name} observed_at")
            age = stamp(now) - stamp(observed)
            if age < timedelta(0) or age.total_seconds() > MAX_FINANCIAL_SOURCE_AGE_SECONDS:
                raise ValueError(f"WEEK {name} raw response is stale or future-dated")
            raw = json.loads(response_path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ValueError(f"WEEK {name} raw response must be a JSON object")
            return raw, observed

        price_observations = observations["price"]
        price_specs = policy["price_sources"]
        if (not isinstance(price_observations, dict) or set(price_observations) != {"sources"}
                or not isinstance(price_observations["sources"], list)
                or len(price_observations["sources"]) != len(price_specs)):
            raise ValueError("WEEK v3 price-source observations are incomplete")
        price_rows: list[tuple[dict[str, Any], dict[str, Any], dict[str, Any], datetime, Any]] = []
        for index, (spec, item) in enumerate(zip(price_specs, price_observations["sources"], strict=True)):
            replay, raw, observed = _replay_source_observation(item=item, source=spec,
                expected_prefix=f"price-{index}", sources_root=sources_root, now=now)
            basis = item.get("date_basis")
            if (item["source_url"] not in base.price.official_urls
                    or not isinstance(basis, dict) or set(basis) != {"field", "value"}
                    or basis.get("field") != spec["date_pointer"]
                    or (spec["date_pointer"] is None and basis.get("value") is not None)
                    or (spec["date_pointer"] is not None
                        and _json_pointer(raw, spec["date_pointer"]) != basis.get("value"))):
                raise ValueError("WEEK price source URL or raw publication-date basis is not approved")
            price_rows.append((spec, item, raw, observed, replay))

        fx_spec = policy["fx_source"]
        fx_replay, fx_observation, fx_observed = _replay_source_observation(
            item=observations["fx"], source=fx_spec, expected_prefix="fx",
            sources_root=sources_root, now=now, is_fx=True)
        fx_date = observations["fx"].get("date_basis")
        fx_rate = observations["fx"].get("rate_basis")
        if (fx_spec["source_url"] not in base.fx.official_urls
                or not isinstance(fx_date, dict) or set(fx_date) != {"field", "value"}
                or fx_date.get("field") != fx_spec["date_pointer"]
                or _json_pointer(fx_observation, fx_spec["date_pointer"]) != fx_date.get("value")
                or not isinstance(fx_rate, dict) or set(fx_rate) != {"field", "value"}
                or fx_rate.get("field") != fx_spec["rate_pointer"]
                or _json_pointer(fx_observation, fx_spec["rate_pointer"]) != fx_rate.get("value")):
            raise ValueError("WEEK FX source URL or raw publication-date/rate basis is not approved")

        class SidecarTransport:
            def __init__(self, rows):
                self._rows = list(rows)
                self._index = 0

            def fetch(self, source_url: str, *, timeout_seconds: float):
                if self._index >= len(self._rows):
                    raise ValueError("unexpected observer replay request")
                expected_url, response = self._rows[self._index]
                self._index += 1
                if source_url != expected_url or not 0 < timeout_seconds <= 30:
                    raise ValueError("observer replay differs from the frozen source policy")
                return response

        transport = SidecarTransport([
            (item["source_url"], replay) for _spec, item, _raw, _observed, replay in price_rows]
            + [(fx_spec["source_url"], fx_replay)])
        def replay_clock():
            return now
        normalized_price, normalized_price_records, price_checked_at, price_valid_until = _normalize_price(
            frozen_price=base_price, policy_sources=price_specs,
            local_derivations=policy["price_derivations"],
            included_components=policy["included_components"], official_urls=base.price.official_urls,
            transport=transport, clock=replay_clock, end=stamp(end), timeout_seconds=1)
        normalized_fx, normalized_fx_record = _normalize_fx(frozen_fx=base_fx,
            policy=fx_spec, official_urls=base.fx.official_urls,
            transport=transport, clock=replay_clock, end=stamp(end), timeout_seconds=1)
        if (transport._index != len(transport._rows) or normalized_price != fresh_price or normalized_fx != fresh_fx
                or stamp(price.checked_at) != stamp(price_checked_at)
                or stamp(price.valid_until) != stamp(price_valid_until)
                or stamp(fx.checked_at) != stamp(fx_observed)
                or stamp(fx.valid_until) != stamp(normalized_fx_record["valid_until"])):
            raise ValueError("WEEK normalized prices or FX differ from independently recomputed approved observations")
        price.check(now, end, freshness_at=price_checked_at)
        fx.check(now, end, freshness_at=fx_observed)
        for item, record in zip(price_observations["sources"], normalized_price_records, strict=True):
            if item["date_basis"] != record["date_basis"]:
                raise ValueError("WEEK price date basis differs from raw source bytes")
        if (fx_date != normalized_fx_record["date_basis"]
                or fx_rate != normalized_fx_record["rate_basis"]):
            raise ValueError("WEEK FX basis differs from raw source bytes")

        ledger_observation = observations["external_liabilities"]
        state_path = sources_root / "shared-ledger.state"
        state, state_observed = read_observation(ledger_observation, name="shared-ledger",
            expected_path=state_path,
            required_fields={"source_url", "response_path", "response_sha256", "observed_at", "date_basis"})
        history_ref = receipt["shared_history_snapshot"]
        if (not isinstance(history_ref, dict) or set(history_ref) != {
                "path", "sha256", "scope_id", "source_identity", "resolved", "unresolved_count",
                "ownership_unknown_count", "unresolved_finance_count", "observed_at", "base_snapshot_sha256"}
                or ledger_observation.get("source_url") is not None
                or Path(history_ref.get("path", "")).absolute() != state_path.absolute()
                or history_ref.get("sha256") != ledger_observation.get("response_sha256")
                or history_ref.get("scope_id") != base.ledger_scope_id
                or history_ref.get("resolved") is not True
                or history_ref.get("unresolved_count") != 0
                or history_ref.get("ownership_unknown_count") != 0
                or history_ref.get("unresolved_finance_count") != 0
                or _utc(history_ref.get("observed_at"), "shared history observed_at") != state_observed
                or history_ref.get("base_snapshot_sha256") != base.shared_history_snapshot.sha256):
            raise ValueError("WEEK current financial history has unresolved or mismatched ownership/liability state")
        runtime_ref = campaign_entry.get("artifacts", {}).get("runtime_config_path", {})
        runtime_path = Path(runtime_ref.get("path", ""))
        if _digest(runtime_path) != runtime_ref.get("sha256"):
            raise ValueError("WEEK runtime source changed before shared-ledger observation")
        runtime = json.loads(runtime_path.read_text(encoding="utf-8"))
        ledger = runtime.get("ledger", {})
        expected_identity = _ledger_source_identity(ledger.get("path", ""), ledger.get("scope_id", ""))
        if (history_ref.get("source_identity") != expected_identity
                or history_ref.get("source_identity") != authority_ref.get("ledger_source_identity")
                or ledger.get("scope_id") != base.ledger_scope_id):
            raise ValueError("WEEK shared-ledger source identity differs from the frozen runtime")
        if (ledger_observation.get("date_basis") != {"field": "/revision",
                "value": str(state.get("revision"))}
                or str(_json_pointer(state, "/revision")) != ledger_observation["date_basis"].get("value")
                or state.get("schema_version") != 1 or state.get("scope_id") != base.ledger_scope_id
                or not isinstance(state.get("revision"), int) or state["revision"] < 1
                or not isinstance(state.get("reservations"), dict)
                or not isinstance(state.get("source_history"), list)
                or state.get("cleanup_open") != [] or state.get("cleanup_blocked") != []
                or state.get("budget_blocked", []) != []):
            raise ValueError("WEEK shared financial ledger is malformed, open, or blocked")
        frozen_history = base.shared_history_snapshot.json()
        reservations = state["reservations"]
        frozen_reservations = frozen_history.get("reservation_sha256")
        if (state.get("scope_id") != frozen_history.get("ledger_scope_id")
                or not isinstance(frozen_reservations, dict)
                or any(key not in reservations or digest(reservations[key]) != value
                    for key, value in frozen_reservations.items())):
            raise ValueError("WEEK shared financial history changed a frozen reservation prefix")
        history_prefix = frozen_history.get("source_history")
        source_history = state["source_history"]
        if (not isinstance(history_prefix, list) or len(source_history) < len(history_prefix)
                or source_history[:len(history_prefix)] != history_prefix):
            raise ValueError("WEEK shared financial history changed its frozen source prefix")
        allowed_cost_hashes = {item.get("cost_sha256") for item in base.entries if isinstance(item, dict)}
        authority_hash = authority_ref["financial_source_sha256"]
        allowed_bindings = {digest(item) for item in base.entries}
        for reservation_id, record in reservations.items():
            if reservation_id in frozen_reservations:
                continue
            financial = record.get("financial") if isinstance(record, dict) else None
            if (not isinstance(financial, dict)
                    or financial.get("authority", {}).get("sha256") != authority_hash
                    or financial.get("batch_id") != base.batch_id
                    or financial.get("stage_id") != base.stage_id
                    or financial.get("shared_history_snapshot") != base.shared_history_snapshot.model_dump(mode="json")
                    or not isinstance(financial.get("binding"), dict)
                    or digest(financial["binding"]) not in allowed_bindings):
                raise ValueError("WEEK ledger contains a foreign or unbound reservation")
        if any(not isinstance(row, dict) or row.get("sha256") not in allowed_cost_hashes
                for row in source_history[len(history_prefix):]):
            raise ValueError("WEEK ledger contains a source-history row outside the approved cost scope")
    except (OSError, TypeError, KeyError, ValueError) as exc:
        raise ValueError("WEEK financial freshness receipt does not match source-bound quote inputs") from exc
    return {"path": str(path), "sha256": receipt_sha256, "entry_id": entry_id,
        "approved_project_ceiling_eur": authority["approved_project_ceiling_eur"],
        "workflow_lifetime_cap_seconds": authority["workflow_lifetime_cap_seconds"]}


def machine_decision(*, authority_ref: dict[str, Any], binding: dict[str, Any],
        variables: dict[str, Any], provider: str, entry_id: str, stage_id: str,
        now: datetime) -> dict[str, Any]:
    """Create one honest decision for one freshly generated provider plan."""
    path = Path(authority_ref.get("path", ""))
    if _digest(path) != authority_ref.get("sha256"):
        raise ValueError("WEEK authority changed before saved-plan admission")
    try:
        authority = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("WEEK authority cannot be re-read before saved-plan admission") from exc
    if (authority.get("authority_type") != AUTHORITY_TYPE
            or authority.get("schema_version") != 2
            or authority.get("approval_status") != "approved"
            or authority.get("stage_id") != stage_id
            or authority.get("draft_sha256") != authority_ref.get("draft_sha256")
            or authority.get("approved_project_ceiling_eur") != authority_ref.get("approved_project_ceiling_eur")
            or authority.get("workflow_lifetime_cap_seconds") != authority_ref.get("workflow_lifetime_cap_seconds")
            or authority.get("plan_policy_id") != PLAN_POLICY
            or authority.get("campaign_scope_sha256") != authority_ref.get("campaign_scope_sha256")):
        raise ValueError("WEEK authority does not admit this stage or plan policy")
    if authority.get("financial_freshness_policy") != authority_ref.get("financial_freshness_policy"):
        raise ValueError("WEEK financial freshness policy differs from the frozen authority")
    policy = authority.get("financial_freshness_policy")
    frozen_review = (isinstance(policy, dict)
        and policy.get("policy_id") == FROZEN_REVIEWED_WEEK_PRICE_POLICY)
    dynamic_policy = (isinstance(policy, dict)
        and policy.get("policy_id") == FINANCIAL_FRESHNESS_POLICY)
    if not (frozen_review or dynamic_policy):
        raise ValueError("WEEK machine authority requires an explicit reviewed-price or freshness policy")
    financial_path = Path(authority_ref.get("financial_source_path", ""))
    if (_digest(financial_path) != authority_ref.get("financial_source_sha256")
            or authority.get("financial_source_sha256") != authority_ref.get("financial_source_sha256")):
        raise ValueError("WEEK financial authorization changed before saved-plan admission")
    decision_source_path = Path(authority.get("decision_source_path", ""))
    if not decision_source_path.is_absolute() or ".." in decision_source_path.parts:
        raise ValueError("WEEK human decision source path is no longer safe")
    if (_digest(decision_source_path) != authority.get("decision_source_sha256")):
        raise ValueError("WEEK human decision source changed before saved-plan admission")
    try:
        decision_source = json.loads(decision_source_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("WEEK human decision source is unavailable before saved-plan admission") from exc
    if (decision_source.get("decision") != "approved"
            or decision_source.get("authority_id") != authority.get("authority_id")
            or decision_source.get("stage_id") != stage_id
            or decision_source.get("draft_sha256") != authority.get("draft_sha256")
            or decision_source.get("approved_project_ceiling_eur") != authority.get("approved_project_ceiling_eur")
            or decision_source.get("workflow_lifetime_cap_seconds") != authority.get("workflow_lifetime_cap_seconds")
            or decision_source.get("financial_freshness_policy") != authority.get("financial_freshness_policy")):
        raise ValueError("WEEK human decision source no longer approves this campaign")
    freshness_receipt = None
    if dynamic_policy:
        receipt_path = authority_ref.get("financial_freshness_receipt_path")
        receipt_sha = authority_ref.get("financial_freshness_receipt_sha256")
        if not isinstance(receipt_path, str) or not isinstance(receipt_sha, str):
            raise ValueError("WEEK authority requires its source-bound financial freshness receipt")
        freshness_receipt = validate_financial_freshness_receipt(
            receipt_path=Path(receipt_path), receipt_sha256=receipt_sha,
            authority_ref=authority_ref, entry_id=entry_id, now=now,
            end=_utc(authority_ref.get("financial_end_utc"), "financial end"))
    elif (authority_ref.get("financial_freshness_receipt_path") is not None
            or authority_ref.get("financial_freshness_receipt_sha256") is not None):
        raise ValueError("WEEK authority does not permit a financial freshness receipt")
    if frozen_review:
        from .financial_controls import FinancialAuthorization
        card = FinancialAuthorization.model_validate_json(financial_path.read_bytes())
        validate_frozen_reviewed_price_policy(policy, authority=authority, card=card,
            now=now, end=_utc(authority["validity_utc"]["not_after_utc"], "validity not_after"))
    entry = next((row for row in authority.get("campaign_entries", [])
                  if isinstance(row, dict) and row.get("entry_id") == entry_id), None)
    if entry is None or provider not in entry.get("providers", []):
        raise ValueError("WEEK authority does not admit this original entry/provider")
    context_checks = {
        "config_sha256": authority_ref.get("config_sha256"),
        "runtime_sha256": authority_ref.get("runtime_sha256"),
        "schedule_sha256": authority_ref.get("schedule_sha256"),
        "scheduled_start": authority_ref.get("scheduled_start"),
    }
    expected_checks = {
        "config_sha256": entry.get("config_sha256"),
        "runtime_sha256": entry.get("artifacts", {}).get("runtime_config_path", {}).get("sha256"),
        "schedule_sha256": entry.get("artifacts", {}).get("schedule_path", {}).get("sha256"),
        "scheduled_start": entry.get("scheduled_start"),
    }
    if context_checks != expected_checks:
        raise ValueError("WEEK lifecycle source identity differs from the approved entry")
    lower, upper = _utc(authority["validity_utc"]["not_before_utc"], "not_before_utc"), _utc(
        authority["validity_utc"]["not_after_utc"], "not_after_utc")
    if not (lower <= now.astimezone(timezone.utc) <= upper):
        raise ValueError("WEEK authority expired before this saved plan")
    expected_run_id = entry.get("run_ids", {}).get(provider)
    if (not isinstance(expected_run_id, str)
            or ("run_id" in variables and variables.get("run_id") != expected_run_id)):
        raise ValueError("fresh Terraform variables do not identify this approved WEEK child")
    provider_binding = entry.get("providers", {}).get(provider)
    if not isinstance(provider_binding, dict):
        raise ValueError("WEEK authority lacks this provider identity")
    identity = provider_binding.get("identity")
    variable_identity_key = {"aws": "account_id", "azure": "subscription_id", "gcp": "project_id"}[provider]
    if variables.get(variable_identity_key) != identity:
        raise ValueError("fresh Terraform variables target a different provider account")
    root_path = Path(binding.get("root", ""))
    terraform_directory = Path(provider_binding.get("terraform_directory", ""))
    if (not root_path.is_absolute() or not terraform_directory.is_absolute()
            or root_path.resolve(strict=True).parent != terraform_directory.resolve(strict=True)
            or root_path.name not in provider_binding.get("terraform_source_sha256", {})
            or binding.get("source_sha256") != provider_binding["terraform_source_sha256"][root_path.name]):
        raise ValueError("saved plan uses a different provider Terraform root or source tree")
    root_binding = entry.get("plan_identity_bindings", {}).get(provider, {}).get(root_path.name)
    if not isinstance(root_binding, dict):
        raise ValueError("WEEK authority does not admit this provider Terraform root")
    exact = root_binding.get("exact")
    required = root_binding.get("required")
    if (not isinstance(exact, dict) or not isinstance(required, list)
            or len(set(required)) != len(required) or set(required) != set(exact)):
        raise ValueError("WEEK authority has an incomplete Terraform identity binding")
    for key in required:
        if key not in variables or type(variables[key]) is not type(exact[key]) or variables[key] != exact[key]:
            raise ValueError(f"fresh Terraform variable {key} differs from the approved WEEK child")
    if root_path.name == "protection" and provider == "gcp":
        reservation_expires_at = authority_ref.get("reservation_expires_at")
        expected_expiry_time = authority_ref.get("expected_expiry_time")
        reservation_id = authority_ref.get("reservation_id")
        lead = root_binding.get("provider_lead_seconds")
        if (not isinstance(reservation_expires_at, str)
                or not isinstance(expected_expiry_time, str)
                or not isinstance(reservation_id, str) or not reservation_id
                or isinstance(lead, bool) or not isinstance(lead, int) or lead < 0):
            raise ValueError("GCP protection admission lacks its original reservation expiry binding")
        original_expiry = _utc(reservation_expires_at, "original reservation expiry")
        expected_trigger = _utc(expected_expiry_time, "original provider expiry trigger")
        planned_trigger = _utc(variables.get("expiry_time"), "Terraform expiry_time")
        if expected_trigger != original_expiry - timedelta(seconds=lead) or planned_trigger != expected_trigger:
            raise ValueError("GCP protection expiry differs from the original reservation and provider lead")
    template_paths = root_binding.get("template_paths")
    if template_paths is not None:
        from .providers.gcp import GcpProviderDriver
        for key, expected_path in template_paths.items():
            path_value, _unique_id = GcpProviderDriver._unique_compute_link(variables.get(key))
            if path_value != expected_path.removeprefix("/compute/v1/") or _unique_id is None:
                raise ValueError(f"GCP {key} is not the approved immutable child template")
    implementation_source_sha256 = entry.get("implementation_source_sha256")
    if not isinstance(implementation_source_sha256, str) or len(implementation_source_sha256) != 64:
        raise ValueError("WEEK authority lacks its implementation source binding")
    repository_root = Path(__file__).resolve().parents[2]
    validate_implementation_source(repository_root, implementation_source_sha256)
    private_provider_root = Path(entry.get("private_root", "")) / provider
    state_path = Path(binding.get("state", ""))
    try:
        if not private_provider_root.is_absolute() or not state_path.is_absolute():
            raise ValueError
        state_path.resolve(strict=False).relative_to(private_provider_root.resolve(strict=True))
    except ValueError as exc:
        raise ValueError("saved plan state path is outside this entry's private provider root") from exc
    decision = {"decision": "approved", "decision_type": "machine_plan_scope_admission",
        "authority_id": authority["authority_id"], "authority_sha256": authority_ref["sha256"],
        "stage_id": stage_id, "entry_id": entry_id, "provider": provider,
        "decision_at_utc": now.astimezone(timezone.utc).isoformat(),
        "plan_policy_id": PLAN_POLICY, "checked_hashes": {key: binding.get(key) for key in (
            "source_sha256", "state_sha256", "variables_sha256", "plan_sha256", "json_sha256")},
        "campaign_scope_sha256": authority["campaign_scope_sha256"],
        "financial_source_sha256": authority["financial_source_sha256"],
        "approved_project_ceiling_eur": authority["approved_project_ceiling_eur"],
        "workflow_lifetime_cap_seconds": authority["workflow_lifetime_cap_seconds"],
        "financial_freshness_receipt_sha256": freshness_receipt["sha256"] if freshness_receipt else None,
        "slot_launch_at": entry.get("launch_at"),
        "allowed_scope": binding.get("scope"), "denial_reasons": [],
        "entry_binding_sha256": _canonical(entry),
        "state_path": binding.get("state"), "terraform_root": binding.get("root")}
    if provider == "gcp" and root_path.name == "protection":
        decision.update(reservation_id=authority_ref["reservation_id"],
            reservation_expires_at=authority_ref["reservation_expires_at"],
            expected_expiry_time=authority_ref["expected_expiry_time"])
    return decision
