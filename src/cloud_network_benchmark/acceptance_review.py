"""Source-backed applicability of completed supervised acceptance to later modes."""
from __future__ import annotations

import hashlib
import json
import copy
from pathlib import Path
import subprocess
from typing import Any, Mapping

import yaml


# The public source contains synthetic values in place of private evidence pins.
# Historical evidence still has to satisfy the original digest and identity checks.
_HUMAN_CAL_POLICY_SHA256 = "0dca17a100f06943576a839c32677000625366fa73db49eb2b62e604cd75cca7"
_HISTORICAL_V3_CONSUMER_REVISION = "0456e94272910de7b7fa061e86fbd6708f836c03"
_HISTORICAL_V3_SOURCE_SHA256 = "8b4805bfd5374bd1205705ec2a11c46f87b2c3e0800e5a4f4e5e38e7a5ae7843"
_O37_WEEK_STAGE_ID = "acceptance-20261129T213133Z-0c021aba"
_O37_WEEK_PARENTS = {
    "V-S1": "20261129T213134Z-exp-903-f33b363d.json",
    "V-S3": "20261129T213134Z-exp-003-9fc280f4.json",
}
_O37_WEEK_REPLAY_RECEIPTS = {
    "V-S1": "2566ad43870a3167e86c1957bb44ea9a114f857977e52d4259e78801758e5034",
    "V-S3": "e1ad5e6e2c12699f30446a8e30a5c016d24864d055af9bab5d74f91f575b0db5",
}
_O37_WEEK_DEVIATIONS = [
    {"entry_id": "V-S1", "provider": "azure", "kind": "timing_coverage_unavailable"},
    {"entry_id": "V-S3", "provider": "aws", "kind": "receiver_duration",
        "observed_seconds": 9.99975, "required_seconds": 10.0},
]
_O37_WEEK_S3_RECEIVER_SECONDS = {
    "single_flow": 10.00025,
    "multi_flow": 9.99975,
}
def _validate_week_quality_decision(decision: Any, evidence: Mapping[str, Any], campaign: Any,
        authority: Mapping[str, Any], week_scope: Mapping[str, Any]) -> dict[str, Any]:
    """Validate a source-pinned, explicitly approved WEEK quality disposition.

    The decision is qualification-only. It cannot grant funds or dispatch, and its
    source is the decision file already pinned by the existing WEEK authority.
    """
    if not isinstance(decision, dict):
        raise ValueError("WEEK quality decision is malformed")
    contract = decision.get("engineering_acceptance")
    if not isinstance(contract, dict):
        raise ValueError("WEEK approval lacks its combined engineering-acceptance disposition")
    expected_contract_fields = {"kind", "schema_version", "authority_id",
        "paid_card_sha256", "stage_id", "draft_sha256", "campaign_scope_sha256", "mode",
        "entry_ids", "o37_stage_id", "o37_entries", "registered_failure_applicability",
        "historical_validation_sha256", "accepted_deviations", "parent_manifests",
        "funding_or_dispatch_by_this_record"}
    if set(contract) != expected_contract_fields:
        raise ValueError("WEEK engineering-acceptance disposition does not match the strict schema")
    expected_card = authority.get("financial_source_sha256")
    campaign_id = authority.get("authority_id")
    campaign_mode = getattr(getattr(campaign, "mode", None), "value", getattr(campaign, "mode", None))
    schedule_entry = getattr(campaign, "schedule_entry", None)
    schedule_value = getattr(schedule_entry, "value", schedule_entry)
    requested_entry = week_scope.get("entry_id")
    requested_scope = week_scope.get("campaign_scope_sha256")
    if (not isinstance(expected_card, str)
            or contract.get("paid_card_sha256") != expected_card
            or contract.get("authority_id") != campaign_id
            or decision.get("authority_id") != campaign_id
            or contract.get("stage_id") != authority.get("stage_id")
            or contract.get("draft_sha256") != authority.get("draft_sha256")
            or contract.get("campaign_scope_sha256") != authority.get("campaign_scope_sha256")
            or requested_scope != authority.get("campaign_scope_sha256")
            or not isinstance(requested_entry, str)
            or getattr(schedule_value, "entry_id", None) != requested_entry
            or contract.get("entry_ids") != [row.get("entry_id") for row in authority.get("campaign_entries", [])]
            or requested_entry not in contract.get("entry_ids", [])
            or campaign_mode != "short_study" or contract.get("mode") != "short_study"
            or contract.get("kind") != "week-engineering-acceptance-disposition"
            or contract.get("schema_version") != 1
            or contract.get("o37_stage_id") != _O37_WEEK_STAGE_ID
            or contract.get("o37_entries") != ["V-S1", "V-S3"]
            or contract.get("registered_failure_applicability") != ["V-S1", "V-S3"]
            or contract.get("funding_or_dispatch_by_this_record") is not False):
        raise ValueError("WEEK quality decision does not bind this exact authority, card, campaign, stage, and scope")
    if contract.get("accepted_deviations") != _O37_WEEK_DEVIATIONS:
        raise ValueError("WEEK quality decision must cover only the two exact O37 deviations")
    historical_hashes = contract.get("historical_validation_sha256")
    if (not isinstance(historical_hashes, dict) or set(historical_hashes) != {"V-S1", "V-S3"}
            or historical_hashes.get("V-S1") != _HISTORICAL_V3_SOURCE_SHA256
            or any(not isinstance(value, str) or len(value) != 64
                or any(c not in "0123456789abcdef" for c in value)
                for value in historical_hashes.values())):
        raise ValueError("WEEK decision must bind the exact per-parent historical validation sources")
    entries = authority.get("campaign_entries")
    if not isinstance(entries, list) or not any(row.get("entry_id") == requested_entry for row in entries if isinstance(row, dict)):
        raise ValueError("WEEK requested entry is absent from the source-bound whole-campaign authority")
    if {str(provider) for provider in campaign.selected_providers} != {"aws", "azure", "gcp"}:
        raise ValueError("WEEK engineering acceptance applicability is limited to the exact all-cloud campaign")
    return contract


def _week_quality_policy(reference: Mapping[str, Any], evidence: Mapping[str, Any], campaign: Any) -> dict[str, Any]:
    """Verify the pinned decision and bind its O37 sources for the shared verifier."""
    authority_ref = reference.get("authority")
    if not isinstance(authority_ref, dict):
        raise ValueError("WEEK quality policy lacks the existing whole-campaign authority reference")
    authority_path = _regular(authority_ref.get("path", ""))
    if _digest(authority_path) != authority_ref.get("sha256"):
        raise ValueError("WEEK authority source hash differs")
    try:
        authority = json.loads(authority_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("WEEK authority source is unreadable") from exc
    from .week_plan_authority import AUTHORITY_TYPE
    expected_authority = {"authority_type": AUTHORITY_TYPE, "schema_version": 2,
        "approval_status": "approved"}
    if any(authority.get(key) != value for key, value in expected_authority.items()):
        raise ValueError("WEEK quality policy requires the existing validated whole-campaign authority")
    for key in ("authority_id", "stage_id", "draft_sha256", "campaign_scope_sha256",
            "financial_source_sha256", "workflow_lifetime_cap_seconds", "approved_project_ceiling_eur"):
        if authority.get(key) != authority_ref.get(key):
            raise ValueError(f"WEEK authority reference differs from its source: {key}")
    if (authority_ref.get("financial_source_path") != reference.get("financial_source_path")
            or _digest(_regular(reference.get("financial_source_path", ""))) != authority.get("financial_source_sha256")):
        raise ValueError("WEEK paid card differs from the authority's exact financial source")
    decision_path = _regular(authority.get("decision_source_path", ""))
    if _digest(decision_path) != authority.get("decision_source_sha256"):
        raise ValueError("WEEK human decision source differs from the validated authority")
    try:
        decision = json.loads(decision_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("WEEK human decision source is unreadable") from exc
    if (decision.get("decision") != "approved"
            or decision.get("authority_id") != authority.get("authority_id")
            or decision.get("stage_id") != authority.get("stage_id")
            or decision.get("draft_sha256") != authority.get("draft_sha256")
            or decision.get("approved_project_ceiling_eur") != authority.get("approved_project_ceiling_eur")
            or decision.get("workflow_lifetime_cap_seconds") != authority.get("workflow_lifetime_cap_seconds")
            or decision.get("financial_freshness_policy") != authority.get("financial_freshness_policy")):
        raise ValueError("WEEK human decision source does not match the existing approved authority")
    schedule_entry = getattr(campaign, "schedule_entry", None)
    schedule_value = getattr(schedule_entry, "value", schedule_entry)
    requested_entry = getattr(schedule_value, "entry_id", None)
    declared_entry = reference.get("entry_id")
    if (not isinstance(requested_entry, str) or not requested_entry
            or (declared_entry is not None and declared_entry != requested_entry)):
        raise ValueError("WEEK quality policy entry differs from the requested original schedule entry")
    scope_binding = {**authority_ref, "entry_id": declared_entry or requested_entry}
    decision_contract = _validate_week_quality_decision(decision, evidence, campaign,
        authority, scope_binding)
    historical_refs = reference.get("historical_validation")
    if not isinstance(historical_refs, dict) or set(historical_refs) != {"V-S1", "V-S3"}:
        raise ValueError("WEEK quality policy must provide historical source refs for both original parents")
    for entry, expected_hash in decision_contract["historical_validation_sha256"].items():
        source_ref = historical_refs.get(entry)
        if not isinstance(source_ref, dict) or source_ref.get("sha256") != expected_hash:
            raise ValueError("WEEK historical source ref differs from the exact authority-bound decision")
    accepted = reference.get("accepted_campaigns")
    if not isinstance(accepted, list) or len(accepted) != 2:
        raise ValueError("WEEK quality policy must bind exactly the two original O37 parents")
    if accepted != evidence.get("accepted_campaigns"):
        raise ValueError("WEEK quality policy parent references differ from public paid acceptance evidence")
    names = {Path(str(row.get("path", ""))).name for row in accepted if isinstance(row, dict)}
    if names != set(_O37_WEEK_PARENTS.values()):
        raise ValueError("WEEK quality policy names different O37 parent manifests")
    receipts = reference.get("replay_receipts")
    if not isinstance(receipts, dict) or set(receipts) != {"V-S1", "V-S3"}:
        raise ValueError("WEEK quality policy lacks both exact O37 replay receipts")
    for entry, digest in _O37_WEEK_REPLAY_RECEIPTS.items():
        row = receipts.get(entry)
        if not isinstance(row, dict) or row.get("sha256") != digest:
            raise ValueError("WEEK quality policy replay receipt identity differs")
    # Bind the original full manifest identities in the signed decision as well
    # as the exact fixed filenames. Values are read-only source references.
    parent_rows = decision_contract.get("parent_manifests")
    expected_by_name = {Path(row["path"]).name: row for row in parent_rows
        if isinstance(row, dict) and isinstance(row.get("path"), str)} if isinstance(parent_rows, list) else {}
    if set(expected_by_name) != set(_O37_WEEK_PARENTS.values()):
        raise ValueError("WEEK quality decision lacks exact original parent bindings")
    for row in accepted:
        parent_path = _regular(row.get("path", ""))
        pinned = expected_by_name.get(parent_path.name)
        if (pinned is None or pinned.get("path") != str(parent_path)
                or pinned.get("sha256") != row.get("sha256")):
            raise ValueError("WEEK quality decision differs from the original parent source")
    return decision_contract


def _cal_quality_policy(reference: Mapping[str, Any]) -> dict[str, Any]:
    """Validate the exact delegated human policy; this record grants no execution authority."""
    path = _regular(reference.get("path", ""))
    if _digest(path) != reference.get("sha256") or reference.get("sha256") != _HUMAN_CAL_POLICY_SHA256:
        raise ValueError("CAL quality policy source is not the delegated human record")
    try:
        policy = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("CAL quality policy source is unreadable") from exc
    source = policy.get("source_message", {}) if isinstance(policy, dict) else {}
    expected = ("genuine-human-engineering-quality-and-CAL-delegation", 1,
        "4ed52f2a-a076-4830-8dfc-0ce61aedcdb7", "53b9e01843ecc696b34cae4bbbf25f80c536727ab3caf69b3266b4cf74786930")
    if (policy.get("kind"), policy.get("schema_version"), source.get("message_id"), source.get("raw_line_sha256")) != expected:
        raise ValueError("CAL quality policy does not match the delegated human instruction")
    if policy.get("funding_or_dispatch_by_this_record") is not False or policy.get("new_spending_ceiling_or_reserve_release") is not False:
        raise ValueError("CAL quality policy cannot authorize spending or dispatch")
    return policy


def _cal_cleanup_closeout(reference: Mapping[str, Any], original: Any, child: Any) -> None:
    """Consume existing source-bound terminal closeout, recovery, and absence evidence."""
    closeout_ref = reference.get("terminal_closeout")
    if not isinstance(closeout_ref, dict):
        raise ValueError("CAL quality policy lacks the existing terminal closeout source")
    closeout_path = _regular(closeout_ref.get("path", ""))
    if _digest(closeout_path) != closeout_ref.get("sha256"):
        raise ValueError("CAL terminal closeout hash differs")
    closeout = json.loads(closeout_path.read_text(encoding="utf-8"))
    if (closeout.get("kind") != "O37-terminal-failed-data-partial-with-recovered-cleanup"
            or closeout.get("stage_id") != reference.get("stage_id")
            or closeout.get("current_cleanup_closed") is not True):
        raise ValueError("CAL terminal closeout identity or cleanup state is not closed")
    expected_commit = getattr(getattr(original.config_provenance, "implementation_git_commit", None), "value", None)
    if expected_commit:
        if closeout.get("measurement_source") != expected_commit:
            raise ValueError("CAL terminal closeout does not bind the original measurement source commit")

    def read_bound(name: str) -> tuple[Path, dict[str, Any]]:
        ref = closeout.get(name)
        if not isinstance(ref, dict):
            raise ValueError(f"CAL terminal closeout lacks {name} reference")
        path = _regular(ref.get("path", ""))
        if _digest(path) != ref.get("sha256"):
            raise ValueError(f"CAL terminal closeout {name} hash differs")
        return path, json.loads(path.read_text(encoding="utf-8"))

    original_journal, _ = read_bound("original_failed_journal")
    reconciliation_path, reconciliation = read_bound("cleanup_reconciliation")
    absence_path, absence = read_bound("independent_absence")
    expected = absence.get("expected_children")
    if (not isinstance(absence.get("kind"), str) or absence.get("stage_id") != reference.get("stage_id")
            or absence.get("status") != "PASS" or not isinstance(absence.get("rows"), list)
            or len(absence["rows"]) != 11
            or any(row.get("passed") is not True or row.get("resource_mutation") is True for row in absence["rows"])
            or reconciliation.get("stage_id") != reference.get("stage_id")
            or reconciliation.get("measurement_not_resumed") is not True):
        raise ValueError("CAL terminal cleanup proof is incomplete or resumed measurement")
    group = [entry_id for entry_id, providers in (expected or {}).items()
        if isinstance(providers, dict) and providers.get(str(child.provider)) == child.run_id]
    if len(group) != 1 or set(expected or {}) != {"V-S1", "V-S3"}:
        raise ValueError("CAL absence proof does not bind the original selected child identity")
    run_groups = expected[group[0]]
    if ({str(item.provider): item.run_id for item in original.child_runs} != run_groups
            or closeout.get("original_failed_journal", {}).get("sha256") != _digest(original_journal)):
        raise ValueError("CAL terminal closeout differs from the original failed campaign")
    reconciliation_entries = reconciliation.get("entries", {})
    entry = reconciliation_entries.get(group[0]) if isinstance(reconciliation_entries, dict) else None
    if (not isinstance(entry, dict) or entry.get("cleanup_open") is not False
            or entry.get("execution") != "not_resumed" or entry.get("state") != "failed"):
        raise ValueError("CAL terminal cleanup reconciliation is open or does not preserve failure")
    provider_evidence = closeout.get("provider_evidence", {}).get(group[0])
    if not isinstance(provider_evidence, dict):
        raise ValueError("CAL terminal closeout lacks provider recovery evidence")
    closed = provider_evidence.get("current_provider_cleanup_closed")
    if not isinstance(closed, dict) or set(closed) != {"aws", "azure", "gcp"} or not all(v is True for v in closed.values()):
        raise ValueError("CAL terminal provider cleanup remains open")
    recovery_ref = provider_evidence.get("saved_recovery")
    if not isinstance(recovery_ref, dict):
        raise ValueError("CAL terminal closeout lacks saved recovery source")
    recovery_path = _regular(recovery_ref.get("path", ""))
    if _digest(recovery_path) != recovery_ref.get("sha256"):
        raise ValueError("CAL saved recovery source hash differs")
    recovery = json.loads(recovery_path.read_text(encoding="utf-8"))
    rows = recovery.get("providers")
    if (not isinstance(rows, list) or {row.get("provider") for row in rows} != {"aws", "azure", "gcp"}
            or any(row.get("cleanup_open") is not False or row.get("creation_may_have_started") is not False
                or row.get("expiry_registered") is not False for row in rows)):
        raise ValueError("CAL saved recovery still records an open provider cleanup")
    # Keep exact references live in this scope; hashes above bind both independent evidence files.
    if not reconciliation_path.is_file() or not absence_path.is_file():
        raise ValueError("CAL terminal cleanup evidence disappeared")


def _cal_replay_parent(reference: Mapping[str, Any], original_ref: Mapping[str, Any],
                       original: Any, selected: set[str]) -> tuple[Any, Path]:
    """Bind a restored replay parent and receipt to the unchanged original campaign."""
    from .manifests import CampaignManifest, ChildRunManifest

    rows = reference.get("replay_campaigns")
    if not isinstance(rows, list) or not rows:
        raise ValueError("CAL quality policy lacks original-to-replay campaign bindings")
    matches = [row for row in rows if isinstance(row, dict)
        and row.get("original_parent", {}).get("path") == original_ref.get("path")]
    if len(matches) != 1:
        raise ValueError("CAL quality policy must map each original parent to exactly one replay parent")
    mapping = matches[0]
    original_binding = mapping.get("original_parent", {})
    replay_binding = mapping.get("replay_parent", {})
    if (original_binding.get("sha256") != original_ref.get("sha256")
            or not isinstance(replay_binding, dict)):
        raise ValueError("CAL replay mapping differs from the reviewed original parent")
    replay_path = _regular(replay_binding.get("path", ""))
    replay_root = Path(reference.get("replay_repository_root", ""))
    if (not replay_root.is_absolute() or replay_root.is_symlink() or not replay_root.is_dir()
            or any(parent.is_symlink() for parent in replay_root.parents)):
        raise ValueError("CAL replay repository root is unavailable")
    if _digest(replay_path) != replay_binding.get("sha256"):
        raise ValueError("CAL replay parent source hash differs")
    replay = CampaignManifest.model_validate_json(replay_path.read_bytes())
    if (replay.campaign_id != original.campaign_id or replay.mode != original.mode
            or replay.config_id != original.config_id or replay.scenario != original.scenario
            or set(map(str, replay.selected_providers)) != selected
            or replay.config_provenance.sha256 != original.config_provenance.sha256
            or replay.config_provenance.resolved_sha256 != original.config_provenance.resolved_sha256
            or replay.config_provenance.implementation_git_commit != original.config_provenance.implementation_git_commit):
        raise ValueError("CAL restored replay parent identity differs from its original campaign")
    receipt_ref = reference.get("replay_receipt")
    if not isinstance(receipt_ref, dict):
        raise ValueError("CAL quality policy lacks the archive replay receipt")
    receipt_path = _regular(receipt_ref.get("path", ""))
    if _digest(receipt_path) != receipt_ref.get("sha256"):
        raise ValueError("CAL archive replay receipt hash differs")
    try:
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("CAL archive replay receipt is unreadable") from exc
    if (not isinstance(receipt, dict) or receipt.get("status") not in {"replayed", "replayed_invalid"}
            or not isinstance(receipt.get("capsule_sha256"), str)):
        raise ValueError("CAL archive replay receipt is incomplete")
    manifests = receipt.get("replayed_manifests", {})
    receipt_parent = manifests.get("parent", {}) if isinstance(manifests, dict) else {}
    receipt_children = manifests.get("children", {}) if isinstance(manifests, dict) else {}
    archive_rows, validations = receipt.get("archives"), receipt.get("validation")
    providers = {str(child.provider): child for child in replay.child_runs}
    receipt_parent_path = Path(receipt_parent.get("path", ""))
    if not receipt_parent_path.is_absolute():
        receipt_parent_path = replay_root / receipt_parent_path
    if (receipt_parent_path.resolve() != replay_path.resolve()
            or receipt_parent.get("sha256") != replay_binding.get("sha256")
            or not isinstance(receipt_children, dict) or set(receipt_children) != selected
            or not isinstance(archive_rows, dict) or set(archive_rows) != selected
            or not isinstance(validations, dict) or set(validations) != selected
            or set(providers) != selected):
        raise ValueError("CAL archive replay receipt provider or parent identities differ")
    for provider, child_ref in providers.items():
        child_path = Path(child_ref.manifest_path)
        if not child_path.is_absolute():
            child_path = replay_root / child_path
        child_path = _regular(child_path)
        receipt_child = receipt_children[provider]
        receipt_child_path = Path(receipt_child.get("path", ""))
        if not receipt_child_path.is_absolute():
            receipt_child_path = replay_root / receipt_child_path
        archive = archive_rows[provider]
        validation = validations[provider]
        child = ChildRunManifest.model_validate_json(child_path.read_bytes())
        if (receipt_child_path.resolve() != child_path.resolve()
                or _digest(child_path) != receipt_child.get("sha256")
                or not archive.get("manifest_sha256") or not archive.get("completion_generation")
                or validation.get("result", {}).get("run_id") != child.run_id
                or child.run_id != child_ref.run_id or str(child.provider) != provider
                or child.campaign_id != replay.campaign_id):
            raise ValueError("CAL replay child, archive generation, and validation identities differ")
    return replay, replay_root


def _cal_original_state_allowed(state: Any, *, quality_policy: bool) -> bool:
    allowed = {"succeeded", "failed", "partially_complete"} if quality_policy else {"succeeded"}
    return str(state) in allowed


def _cal_replay_disposition(result: Any, replay: Any, descriptor: Any) -> None:
    """Allow only useful replayed S1 measurements plus a diagnosed multi-flow log defect."""
    from .validation import DataValidity

    for candidate in (result, replay):
        metrics = (candidate.metrics.model_dump(mode="json").get("value")
                   if hasattr(candidate.metrics, "model_dump") else candidate.metrics.value)
        units = metrics.get("units") if isinstance(metrics, dict) else None
        if not isinstance(units, list):
            raise ValueError("CAL quality disposition requires replayed per-unit metrics")
        by_phase = {row.get("phase"): row for row in units if isinstance(row, dict)}
        idle, single = by_phase.get("idle_latency"), by_phase.get("single_flow")
        if not idle or not single:
            raise ValueError("CAL quality disposition requires idle and single-flow evidence")
        idle_rtt = idle.get("rtt", {}).get("median_us", {}).get("value")
        single_rtt = single.get("rtt", {}).get("median_us", {}).get("value")
        tcp = single.get("tcp", {})
        if (idle_rtt is None or idle.get("sample_count", 0) <= 0
                or single_rtt is None or single.get("sample_count", 0) <= 0
                or tcp.get("throughput_gbps", {}).get("value") is None
                or tcp.get("received_bytes", {}).get("value", 0) <= 0
                or tcp.get("measured_seconds", {}).get("value") is None):
            raise ValueError("CAL quality disposition lacks attributable idle RTT or single-flow receiver evidence")
        errors = [finding for finding in candidate.findings if str(finding.severity) == "error"]
        if any(finding.code not in {"native.iperf3.error", "comparison.ineligible"} for finding in errors):
            raise ValueError("CAL quality disposition cannot waive native integrity or unclassified errors")
        if any(finding.code == "native.iperf3.error" for finding in errors):
            _validate_boundary_only_iperf3_errors(errors, descriptor)
        for unit in (idle, single):
            coverage = unit.get("coverage", {})
            requested = coverage.get("requested_seconds")
            observed = coverage.get("observed_receiver_seconds", {}).get("value")
            if unit is idle:
                observed = coverage.get("active_probe_seconds", {}).get("value")
            if (not isinstance(requested, (int, float)) or not isinstance(observed, (int, float))
                    or requested <= 0 or observed < requested - min(requested * .01, 1.0)):
                raise ValueError("CAL quality duration falls outside the delegated tolerance")
        if str(candidate.validation_status.data_validity) == str(DataValidity.INVALID) and not errors:
            raise ValueError("CAL invalid replay has no explicitly permitted multi-flow diagnostic finding")


def _week_replay_disposition(result: Any, replay: Any, entry_id: str, provider: str,
        descriptor: Any | None = None) -> None:
    """Accept only the two exact O37 engineering deviations under a pinned decision."""
    from .validation import DataValidity

    def validity(candidate: Any) -> Any:
        value = candidate.validation_status.data_validity
        return getattr(value, "value", value)

    def severity(finding: Any) -> Any:
        value = finding.severity
        return getattr(value, "value", value)

    if entry_id == "V-S1" and provider == "azure":
        allowed = {"timing.coverage_unavailable", "comparison.ineligible", "native.iperf3.error"}
    elif entry_id == "V-S3" and provider == "aws":
        allowed = {"timing.coverage_unavailable", "comparison.ineligible"}
    else:
        allowed = {"comparison.ineligible"}
    for candidate in (result, replay):
        findings = [finding for finding in candidate.findings if severity(finding) in {"error", "warning"}]
        if any(finding.code not in allowed for finding in findings):
            raise ValueError("WEEK quality disposition contains an unapproved or common finding")
        boundary_errors = [finding for finding in findings if finding.code == "native.iperf3.error"]
        if boundary_errors:
            if entry_id != "V-S1" or provider != "azure" or descriptor is None:
                raise ValueError("WEEK native iperf3 error is outside the exact O37 Azure S1 deviation")
            _validate_boundary_only_iperf3_errors(boundary_errors, descriptor)
        metrics = (candidate.metrics.model_dump(mode="json").get("value")
                   if hasattr(candidate.metrics, "model_dump") else candidate.metrics.value)
        units = metrics.get("units") if isinstance(metrics, dict) else None
        if not isinstance(units, list):
            raise ValueError("WEEK quality disposition requires replayed per-unit metrics")
        if entry_id == "V-S1" and provider == "azure":
            incomplete = [unit for unit in units
                if isinstance(unit, dict) and not (unit.get("coverage", {}).get("complete") is True)]
            if not incomplete or any(unit.get("coverage", {}).get("unavailable_reason") is None
                    for unit in incomplete):
                raise ValueError("WEEK S1 Azure replay does not contain the exact timing-coverage deviation")
            if validity(candidate) == DataValidity.INVALID.value and not boundary_errors:
                raise ValueError("WEEK S1 Azure replay has invalid native data beyond unavailable timing coverage")
        elif entry_id == "V-S3" and provider == "aws":
            loaded = {unit.get("phase"): unit for unit in units if isinstance(unit, dict)
                and unit.get("phase") in {"single_flow", "multi_flow"}}
            if set(loaded) != {"single_flow", "multi_flow"}:
                raise ValueError("WEEK S3 AWS replay lacks both loaded TCP phases")
            observed = []
            for phase in ("single_flow", "multi_flow"):
                unit = loaded[phase]
                coverage = unit.get("coverage", {})
                tcp = unit.get("tcp", {})
                receiver_seconds = coverage.get("observed_receiver_seconds", {}).get("value")
                received_bytes = tcp.get("received_bytes", {}).get("value")
                throughput = tcp.get("throughput_gbps", {}).get("value")
                if (coverage.get("requested_seconds") != 10
                        or not isinstance(unit.get("sample_count"), int) or unit["sample_count"] < 1
                        or not isinstance(unit.get("receiver_interval_count"), int)
                        or unit["receiver_interval_count"] < 1
                        or not isinstance(receiver_seconds, (int, float)) or isinstance(receiver_seconds, bool)
                        or not isinstance(received_bytes, (int, float)) or isinstance(received_bytes, bool)
                        or received_bytes <= 0 or not isinstance(throughput, (int, float))
                        or isinstance(throughput, bool) or throughput <= 0):
                    raise ValueError("WEEK S3 AWS replay lacks a loaded receiver result for both TCP phases")
                observed.append(receiver_seconds)
                if phase == "single_flow" and coverage.get("complete") is not True:
                    raise ValueError("WEEK S3 AWS single-flow receiver coverage differs from the original source")
                if (phase == "multi_flow" and (coverage.get("complete") is not False
                        or not isinstance(coverage.get("unavailable_reason"), str)
                        or not coverage["unavailable_reason"].strip())):
                    raise ValueError("WEEK S3 AWS multi-flow receiver deviation differs from the original source")
            if observed != [_O37_WEEK_S3_RECEIVER_SECONDS[phase]
                    for phase in ("single_flow", "multi_flow")]:
                raise ValueError("WEEK S3 AWS receiver durations differ from the exact source observations")
            if validity(candidate) == DataValidity.INVALID.value:
                raise ValueError("WEEK S3 AWS replay has invalid native data beyond the exact receiver duration")
        elif validity(candidate) != DataValidity.VALID.value:
            raise ValueError("WEEK original child is not natively valid outside the two exact deviations")


def _validate_registered_failure_applicability(record: Any, campaign_mode: str,
        week_decision: Mapping[str, Any] | None = None) -> None:
    """Keep the registered waiver unchanged; permit only a bound WEEK decision."""
    from .failure_waiver import validate_later_stage, validate_registered_failure_record

    if week_decision is None:
        validate_later_stage(record, {"calibration": "calibration",
            "diagnostic_day": "day"}.get(campaign_mode, "unsupported"))
        return
    if (campaign_mode != "short_study"
            or week_decision.get("o37_stage_id") != _O37_WEEK_STAGE_ID
            or week_decision.get("registered_failure_applicability") != ["V-S1", "V-S3"]):
        raise ValueError("WEEK approval does not explicitly bind the exact registered applicability")
    validate_registered_failure_record(record)


def _cal_historical_results(reference: Mapping[str, Any], selected: set[str], *,
        expected_source_sha256: str | None = None) -> dict[str, tuple[Any, Any, Any]]:
    """Verify the pinned historical V3 consumer outputs without rerunning them under V4."""
    from .contracts.validation import ValidationResult, ValidatorInput

    if not isinstance(reference, Mapping) or not isinstance(reference.get("path"), str):
        raise ValueError("CAL quality policy lacks historical validation source binding")
    source_path = _regular(reference.get("path", ""))
    expected_source_sha256 = expected_source_sha256 or _HISTORICAL_V3_SOURCE_SHA256
    if (_digest(source_path) != reference.get("sha256")
            or reference.get("sha256") != expected_source_sha256):
        raise ValueError("historical validation source hash differs")
    try:
        source = json.loads(source_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("CAL historical validation source is unreadable") from exc
    if not isinstance(source, dict) or source.get("kind") != "O37-original-V3-semantic-revalidation":
        raise ValueError("CAL historical validation source kind is unsupported")
    consumer = source.get("historical_consumer")
    if not isinstance(consumer, dict) or consumer.get("clean") is not True:
        raise ValueError("CAL historical consumer identity is incomplete or dirty")
    if consumer.get("revision") != _HISTORICAL_V3_CONSUMER_REVISION:
        raise ValueError("CAL historical consumer revision is not the qualified V3 consumer")
    root = Path(consumer.get("repository_root", ""))
    if (not root.is_absolute() or root.is_symlink() or not root.is_dir()
            or any(parent.is_symlink() for parent in root.parents)):
        raise ValueError("CAL historical consumer repository root is unavailable")
    def git_value(*args: str) -> str:
        completed = subprocess.run(["git", "-C", str(root), *args], check=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        return completed.stdout.strip()
    if (git_value("rev-parse", "HEAD") != consumer.get("revision")
            or git_value("rev-parse", "HEAD^{tree}") != consumer.get("tree")
            or git_value("status", "--porcelain", "--untracked-files=all")):
        raise ValueError("CAL historical consumer repository revision/tree/clean state differs")
    fixed_modules = {"validation_module": "src/cloud_network_benchmark/validation.py",
        "build_bundle_module": "src/cloud_network_benchmark/build_bundle.py"}
    for name, expected_relative in fixed_modules.items():
        binding = consumer.get(name)
        if not isinstance(binding, dict):
            raise ValueError(f"CAL historical consumer lacks {name} binding")
        recorded_path = Path(binding.get("path", ""))
        expected_path = root / expected_relative
        if (recorded_path.is_absolute() and recorded_path.resolve() != expected_path.resolve()
                or not recorded_path.is_absolute() and recorded_path.as_posix() != expected_relative):
            raise ValueError(f"CAL historical consumer {name} path differs")
        module_path = _regular(expected_path)
        committed = subprocess.run(["git", "-C", str(root), "show", f"HEAD:{expected_relative}"],
            check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout
        if (hashlib.sha256(committed).hexdigest() != binding.get("sha256")
                or _digest(module_path) != binding.get("sha256")):
            raise ValueError(f"CAL historical consumer {name} source hash differs")
    original_source = source.get("original_measurement_source")
    if not isinstance(original_source, str) or not original_source:
        raise ValueError("CAL historical source lacks its original measurement binding")
    materialization_root = Path(source.get("materialization_root", ""))
    if (not materialization_root.is_absolute() or materialization_root.is_symlink()
            or not materialization_root.is_dir()):
        raise ValueError("CAL historical materialization root is unavailable")
    rows = source.get("rows")
    if not isinstance(rows, dict) or set(rows) != selected:
        raise ValueError("CAL historical validation provider set differs from the requested scope")
    verified: dict[str, tuple[Any, Any, Any]] = {}
    for provider, row in rows.items():
        if not isinstance(row, dict):
            raise ValueError("CAL historical validation row is malformed")
        def bound_json(key: str) -> tuple[Path, dict[str, Any]]:
            ref = row.get(key)
            if not isinstance(ref, dict):
                raise ValueError(f"CAL historical validation lacks {key} source")
            path = _regular(ref.get("path", ""))
            if _digest(path) != ref.get("sha256"):
                raise ValueError(f"CAL historical {key} hash differs")
            return path, json.loads(path.read_text(encoding="utf-8"))
        descriptor_path, descriptor_json = bound_json("descriptor")
        result_path, saved_json = bound_json("saved_result")
        result_json = row.get("result")
        if result_json != saved_json:
            # Current cc146 V3 semantic revalidation differs only in comparison-only fields.
            current = row.get("result")
            if not isinstance(current, dict):
                raise ValueError("CAL historical validation result is malformed")
            old_core, new_core = copy.deepcopy(saved_json), copy.deepcopy(current)
            for core in (old_core, new_core):
                status = core.get("validation_status", {})
                status.pop("comparison_eligibility", None)
                status.pop("comparison_reasons", None)
                core["findings"] = [finding for finding in core.get("findings", [])
                    if finding.get("code") != "comparison.ineligible"]
            if old_core != new_core:
                raise ValueError("CAL V3 semantic result differs beyond comparison-only findings")
        descriptor = ValidatorInput.model_validate_json(descriptor_path.read_bytes())
        saved_result = ValidationResult.model_validate(saved_json)
        historical_result = ValidationResult.model_validate(result_json)
        if (descriptor.identity.run_id != saved_result.run_id or descriptor.identity.run_id != historical_result.run_id
                or str(descriptor.identity.provider) != provider
                or descriptor.implementation_git_commit.value != original_source
                or row.get("artifact_count") != len(descriptor.artifact_records)):
            raise ValueError("CAL historical descriptor/result identity or artifact count differs")
        child_root = Path(descriptor.child_result_root).resolve(strict=True)
        materialized = materialization_root.resolve(strict=True)
        if not child_root.is_relative_to(materialized):
            raise ValueError("CAL historical descriptor points outside its bound materialization root")
        config_path = Path(descriptor.config_snapshot_path)
        resolved_path = Path(descriptor.resolved_snapshot_path)
        if not config_path.is_absolute():
            config_path = child_root / config_path
        if not resolved_path.is_absolute():
            resolved_path = child_root / resolved_path
        if (_digest(_regular(config_path)) != descriptor.config_sha256
                or descriptor.resolved_sha256.value is None
                or _digest(_regular(resolved_path)) != descriptor.resolved_sha256.value):
            raise ValueError("CAL historical descriptor config source or resolved snapshot hash differs")
        for artifact in descriptor.artifact_records:
            artifact.verify_materialized_file(child_root)
        verified[provider] = (saved_result, historical_result, descriptor)
    return verified


def _validate_boundary_only_iperf3_errors(findings: list[Any], descriptor: Any) -> None:
    """Confirm every iperf3 error row lies outside all complete JSONL sessions."""
    import re

    records = {row.artifact_id: row for row in descriptor.artifact_records}
    for finding in findings:
        if finding.code != "native.iperf3.error":
            continue
        match = re.search(r"line ([0-9]+): iperf3 error event", finding.message)
        record = records.get(finding.artifact_id)
        if match is None or record is None or not record.path.endswith(".jsonl"):
            raise ValueError("CAL native error finding lacks a source-bound JSONL location")
        path = Path(record.path)
        if not path.is_absolute():
            path = Path(descriptor.child_result_root) / path
        if _digest(_regular(path)) != record.sha256.value:
            raise ValueError("CAL native error source hash differs")
        events = []
        try:
            for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if line.strip():
                    item = json.loads(line)
                    if not isinstance(item, dict):
                        raise ValueError("JSONL event is not an object")
                    events.append((line_number, item.get("event")))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("CAL native error JSONL is unreadable") from exc
        error_lines = {number for number, event in events if event == "error"}
        if int(match.group(1)) not in error_lines:
            raise ValueError("CAL native error finding does not match its source row")
        spans = []
        active_start = None
        for number, item in ((line_number, json.loads(line)) for line_number, line in enumerate(
                path.read_text(encoding="utf-8").splitlines(), 1) if line.strip()):
            event = item.get("event")
            if event == "start":
                if active_start is not None:
                    raise ValueError("CAL native server log contains nested sessions")
                active_start = number
            elif event == "end" and active_start is not None:
                payload = item.get("data", item)
                if isinstance(payload, dict) and any(key in payload for key in ("sum_received", "sum", "streams")):
                    spans.append((active_start, number))
                active_start = None
        if not spans:
            raise ValueError("CAL native server log has no complete receiver sessions")
        if any(spans[0][0] < number < spans[-1][1] for number in error_lines):
            raise ValueError("CAL native error occurs inside or between selected server sessions")


def _regular(path: str | Path) -> Path:
    result = Path(path)
    if not result.is_absolute() or any(p.is_symlink() for p in (result, *result.parents)) or not result.is_file():
        raise ValueError("acceptance evidence must identify a regular absolute source file")
    return result


def _digest(path: Path, identity: str | None = None) -> str:
    sha = hashlib.sha256()
    found = identity is None
    tail = b""
    token = identity.encode() if identity else b""
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            sha.update(block)
            if token and token in tail + block:
                found = True
            tail = block[-len(token):] if token else b""
    if not found:
        raise ValueError("supervised failure evidence does not identify the reviewed attempt")
    return sha.hexdigest()


def _runtime_scope_sha256(path: str | Path) -> str:
    """Hash execution-relevant runtime scope while excluding attempt-local paths."""
    source = _regular(path)
    import json
    try:
        runtime = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("failure receipt runtime source is unreadable") from exc
    if not isinstance(runtime, dict):
        raise ValueError("failure receipt runtime source is malformed")
    scope = dict(runtime)
    scope.pop("initialized_campaign_manifest", None)
    ledger = scope.get("ledger")
    if isinstance(ledger, dict):
        scope["ledger"] = {key: value for key, value in ledger.items() if key != "path"}
    providers = scope.get("providers")
    if isinstance(providers, dict):
        normalized_providers = {}
        for name, row in providers.items():
            retained = {key: value for key, value in row.items() if key not in {"sources", "bootstrap_template"}}
            template = row.get("bootstrap_template")
            if template is not None:
                retained["bootstrap_template_sha256"] = _digest(_regular(template))
            normalized_providers[name] = retained
        scope["providers"] = normalized_providers
    refs = scope.get("approval_refs")
    if isinstance(refs, dict):
        scope["approval_refs"] = {name: _digest(_regular(value)) for name, value in refs.items()}
    raw = json.dumps(scope, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _failure_review(reference: Mapping[str, Any], *, required_entries: set[str] | None = None) -> None:
    path = _regular(reference["path"])
    if _digest(path) != reference.get("sha256"):
        raise ValueError("registered supervised failure review changed")
    review = yaml.safe_load(path.read_text())
    if isinstance(review, dict) and review.get("schema_version") == 2:
        from .failure_waiver import (WAIVED_ENTRIES,
            validate_registered_failure_record)
        validate_registered_failure_record(review)
        if required_entries is not None and not required_entries <= set(WAIVED_ENTRIES):
            raise ValueError("waiver review does not cover the requested failure resource")
        return
    checks = review.get("checks") if isinstance(review, dict) else None
    expected = {"V-A-FAIL": "aws", "V-Z-FAIL": "azure", "V-G-FAIL": "gcp"}
    required = set(expected) if required_entries is None else required_entries
    if (not required or not required <= set(expected) or not isinstance(checks, dict)
            or not required <= set(checks) or set(checks) - set(expected) or review.get("schema_version") != 1):
        raise ValueError("registered failure review has missing or unregistered checks")
    attempts = set()
    for registered, provider in expected.items():
        if registered not in required:
            continue
        row = checks[registered]
        attempt = row.get("attempt_id")
        if row.get("provider") != provider or not isinstance(attempt, str) or not attempt or attempt in attempts:
            raise ValueError("registered failure review requires distinct actual provider attempt identities")
        attempts.add(attempt)
        identity = row.get("config_identity")
        if identity is not None:
            if (not isinstance(identity, dict)
                    or any(not isinstance(identity.get(field), str) or len(identity[field]) != 64
                        or any(char not in "0123456789abcdef" for char in identity[field])
                        for field in ("source_config_sha256", "config_sha256", "runtime_config_sha256", "runtime_scope_sha256"))):
                raise ValueError(f"registered {registered} config identity is malformed")
            config = _regular(identity.get("config_path", ""))
            runtime = _regular(identity.get("runtime_config_path", ""))
            if (_digest(config) != identity.get("config_sha256")
                    or _digest(runtime) != identity.get("runtime_config_sha256")
                    or _runtime_scope_sha256(runtime) != identity.get("runtime_scope_sha256")):
                raise ValueError(f"registered {registered} config or runtime identity changed")
        for action in ("server_failure", "expiry", "cleanup"):
            evidence = row.get(action)
            if not isinstance(evidence, dict) or evidence.get("status") != "passed":
                raise ValueError(f"supervised {registered}/{action} has not passed")
            source = _regular(evidence.get("source_path", ""))
            if _digest(source, attempt) != evidence.get("source_sha256"):
                raise ValueError(f"supervised {registered}/{action} source hash differs")
        controller = row.get("controller_loss")
        if not isinstance(controller, dict):
            raise ValueError(f"supervised {registered}/controller_loss requires actual proof or an explicit waiver")
        if controller.get("status") == "passed":
            source = _regular(controller.get("source_path", ""))
            if _digest(source, attempt) != controller.get("source_sha256"):
                raise ValueError(f"supervised {registered}/controller_loss source hash differs")
        elif controller.get("status") == "waived":
            reason = controller.get("reason")
            if not isinstance(reason, str) or not reason.strip():
                raise ValueError(f"supervised {registered}/controller_loss waiver needs an explicit reason")
            waiver_source = _regular(controller.get("source_path", ""))
            if _digest(waiver_source) != controller.get("source_sha256"):
                raise ValueError(f"supervised {registered}/controller_loss waiver source hash differs")
            recovery = row.get("ordinary_recovery")
            if not isinstance(recovery, dict) or recovery.get("status") != "passed":
                raise ValueError(f"supervised {registered}/ordinary_recovery has not passed")
            recovery_source = _regular(recovery.get("source_path", ""))
            if _digest(recovery_source, attempt) != recovery.get("source_sha256"):
                raise ValueError(f"supervised {registered}/ordinary_recovery source hash differs")
            if identity is None:
                raise ValueError(f"supervised {registered} waiver review lacks exact config and runtime identity")
        else:
            raise ValueError(f"supervised {registered}/controller_loss has not passed or been explicitly waived")


def validate_acceptance_scope(evidence: Mapping[str, Any], campaign: Any, *,
        cal_quality_policy: Mapping[str, Any] | None = None,
        week_quality_policy: Mapping[str, Any] | None = None) -> None:
    """Read real source review, manifests and validated native acceptance descriptors.

    A scope review permits different config IDs, durations and calibrated N;
    machine/network/placement intent must still match what acceptance exercised.
    """
    from .manifests import CampaignManifest, ChildRunManifest
    from .contracts.validation import ValidatorInput, ValidationResult
    from .validation import validate_bundle

    if cal_quality_policy is not None and week_quality_policy is not None:
        raise ValueError("CAL and WEEK quality decisions cannot be combined")
    policy = _cal_quality_policy(cal_quality_policy) if cal_quality_policy is not None else None
    week_policy = (_week_quality_policy(week_quality_policy, evidence, campaign)
                   if week_quality_policy is not None else None)
    quality_refs = (week_quality_policy if week_quality_policy is not None else
                    cal_quality_policy if isinstance(cal_quality_policy, Mapping) else {})

    source = _regular(evidence["source_path"])
    if _digest(source) != evidence["source_sha256"]:
        raise ValueError("acceptance review source hash differs")
    declared = yaml.safe_load(source.read_text())
    references = evidence.get("accepted_campaigns")
    if (not isinstance(declared, dict) or declared.get("schema_version") != 1
        or not isinstance(references, list) or not references
        or declared.get("accepted_campaigns") != [r.get("path") for r in references]
        or declared.get("repository_root") != evidence.get("repository_root")
        or declared.get("registered_failure_review") != evidence.get("registered_failure_review", {}).get("path")):
        raise ValueError("acceptance scope wrapper does not match its actual reviewed source")
    selected = {str(p) for p in campaign.selected_providers}
    repository_root = Path(evidence["repository_root"])
    if not repository_root.is_absolute():
        raise ValueError("acceptance repository root must be absolute")
    historical = {}
    if policy is not None:
        historical = _cal_historical_results(quality_refs.get("historical_validation", {}), selected)
    elif week_policy is not None:
        historical_refs = quality_refs["historical_validation"]
        historical_hashes = week_policy["historical_validation_sha256"]
        historical = {entry: _cal_historical_results(historical_refs[entry], selected,
            expected_source_sha256=historical_hashes[entry]) for entry in ("V-S1", "V-S3")}
    matched = False
    for reference in references:
        path = _regular(reference["path"])
        if _digest(path) != reference.get("sha256"):
            raise ValueError("acceptance manifest source changed")
        original_parent = CampaignManifest.model_validate_json(path.read_bytes())
        if original_parent.mode != "acceptance" or not _cal_original_state_allowed(
                original_parent.aggregate_state, quality_policy=policy is not None or week_policy is not None):
            raise ValueError("acceptance campaign has not completed successfully")
        scope_matches = (str(original_parent.scenario) == str(campaign.scenario)
            and {str(p) for p in original_parent.selected_providers} == selected)
        if not scope_matches and week_policy is None:
            continue
        if policy is not None:
            parent, replay_repository_root = _cal_replay_parent(quality_refs, reference, original_parent, selected)
        elif week_policy is not None:
            entry_id = next((name for name, filename in _O37_WEEK_PARENTS.items()
                if Path(reference["path"]).name == filename), None)
            if entry_id is None:
                raise ValueError("WEEK quality decision does not identify an O37 entry")
            historical_ref = quality_refs["historical_validation"][entry_id]
            historical_path = _regular(historical_ref.get("path", ""))
            expected_historical_sha = week_policy["historical_validation_sha256"][entry_id]
            if _digest(historical_path) != historical_ref.get("sha256") or historical_ref.get("sha256") != expected_historical_sha:
                raise ValueError("WEEK historical materialization source hash differs")
            try:
                historical_source = json.loads(historical_path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ValueError("WEEK historical materialization source is unreadable") from exc
            replay_ref = {**quality_refs, "replay_receipt": quality_refs["replay_receipts"][entry_id],
                "replay_repository_root": historical_source.get("materialization_root")}
            parent, replay_repository_root = _cal_replay_parent(replay_ref, reference, original_parent, selected)
        else:
            parent, replay_repository_root = original_parent, repository_root
        if parent.mode != "acceptance" or {str(p) for p in parent.selected_providers} != selected:
            raise ValueError("CAL replay campaign does not cover the reviewed acceptance scope")
        if evidence.get("requested_provider_scope") is not None:
            from .campaign_inputs import provider_scope
            runtime_ref = declared.get("accepted_runtime_configs", {}).get(str(path))
            if not isinstance(runtime_ref, dict):
                raise ValueError("acceptance review must identify its original frozen runtime scope")
            runtime_path = _regular(runtime_ref.get("path", ""))
            if _digest(runtime_path) != runtime_ref.get("sha256"):
                raise ValueError("accepted runtime scope source changed")
            runtime = json.loads(runtime_path.read_text())
            if Path(runtime.get("initialized_campaign_manifest", "")) != path:
                raise ValueError("accepted runtime scope belongs to another campaign")
            accepted_scope = provider_scope({p: row["options"] for p, row in runtime["providers"].items()})
            requested = {p: evidence["requested_provider_scope"][p] for p in selected}
            if accepted_scope != requested:
                raise ValueError("provider account/project or concrete image changed since acceptance")
        original_children = {str(ref.provider): ref for ref in original_parent.child_runs}
        if (policy is not None or week_policy is not None) and ({str(ref.provider) for ref in parent.child_runs} != selected
                or set(original_children) != selected):
            raise ValueError("quality disposition requires native acceptance evidence for every selected provider")
        entry_id = next((name for name, filename in _O37_WEEK_PARENTS.items()
            if Path(reference["path"]).name == filename), None) if week_policy is not None else None
        for ref in parent.child_runs:
            child_path = Path(ref.manifest_path)
            child = ChildRunManifest.model_validate_json(_regular(child_path if child_path.is_absolute() else replay_repository_root / child_path).read_bytes())
            permitted_validity = {"valid", "partial"} if policy is not None or week_policy is not None else {"valid"}
            if (child.campaign_id != parent.campaign_id or child.mode != "acceptance"
                or (child.execution_state != "succeeded" and policy is None and week_policy is None)
                or (child.cleanup_state != "succeeded" and policy is None and week_policy is None)
                or (str(child.validation_status.data_validity) not in permitted_validity and policy is None and week_policy is None)):
                raise ValueError("acceptance child is incomplete, invalid, or not cleaned")
            if policy is not None or week_policy is not None:
                original_ref = original_children[str(child.provider)]
                original_child_path = Path(original_ref.manifest_path)
                original_child = ChildRunManifest.model_validate_json(_regular(
                    original_child_path if original_child_path.is_absolute() else repository_root / original_child_path).read_bytes())
                if (child.run_id != original_child.run_id or child.deployment_id != original_child.deployment_id
                        or child.config_provenance.sha256 != original_child.config_provenance.sha256
                        or child.config_provenance.resolved_sha256 != original_child.config_provenance.resolved_sha256
                        or child.config_provenance.implementation_git_commit != original_child.config_provenance.implementation_git_commit):
                    raise ValueError("quality replay child provenance differs from the unchanged original child")
                _cal_cleanup_closeout(quality_refs, original_parent, original_child)
            if policy is None and week_policy is None:
                result_root = Path(ref.result_path)
                if not result_root.is_absolute():
                    result_root = replay_repository_root / result_root
                validation = ValidationResult.model_validate_json(_regular(result_root / "validation/result.json").read_bytes())
                descriptor = ValidatorInput.model_validate_json(_regular(result_root / "validation/input.json").read_bytes())
                replay = validate_bundle(descriptor, evaluated_at=validation.evaluated_at)
                if validation.run_id != child.run_id or descriptor.identity.run_id != child.run_id:
                    raise ValueError("saved native acceptance validation is absent or invalid")
                if (str(validation.validation_status.data_validity) not in permitted_validity
                        or str(replay.validation_status.data_validity) not in permitted_validity):
                    raise ValueError("saved native acceptance validation is absent or invalid")
                snapshot = _regular(result_root / "config.resolved.json")
            else:
                historical_by_provider = historical[entry_id] if week_policy is not None else historical
                validation, historical_result, descriptor = historical_by_provider[str(child.provider)]
                if validation.run_id != child.run_id or descriptor.identity.run_id != child.run_id:
                    raise ValueError("historical result is not bound to the replay child")
                if week_policy is not None:
                    _week_replay_disposition(validation, historical_result, entry_id,
                        str(child.provider), descriptor)
                else:
                    _cal_replay_disposition(validation, historical_result, descriptor)
                snapshot_path = Path(descriptor.resolved_snapshot_path)
                if not snapshot_path.is_absolute():
                    snapshot_path = Path(descriptor.child_result_root) / snapshot_path
                snapshot = _regular(snapshot_path)
            if _digest(snapshot) != child.config_provenance.resolved_snapshot_sha256.value:
                raise ValueError("accepted resolved config snapshot changed")
            if scope_matches:
                target = next(item for item in campaign.observations if str(item.provider) == str(child.provider))
                accepted = child.resolved_observation
                if accepted.vm_a != target.vm_a or accepted.vm_b != target.vm_b:
                    raise ValueError("acceptance VM image/network intent differs from requested study")
                tested_placement = accepted.placement.model_dump(exclude={"name"})
                target_placement = target.placement.model_dump(exclude={"name"})
                if tested_placement != target_placement:
                    raise ValueError("acceptance placement intent differs from requested study")
        matched = matched or scope_matches
    if not matched:
        raise ValueError("no completed acceptance covers this provider/scenario scope")
    _failure_review(evidence["registered_failure_review"])
    failure_path = _regular(evidence["registered_failure_review"]["path"])
    failure_review = yaml.safe_load(failure_path.read_text(encoding="utf-8"))
    if isinstance(failure_review, dict) and failure_review.get("schema_version") == 2:
        from .failure_waiver import NORMAL_ENTRIES
        campaign_mode = getattr(campaign.mode, "value", campaign.mode)
        # The approved decision object is available only through the separately
        # pinned WEEK opt-in; it does not edit or widen failure_waiver.py policy.
        _validate_registered_failure_applicability(failure_review, campaign_mode,
            week_decision=week_policy)
        rows = failure_review["checks"]["V-A-FAIL"]["normal_acceptance"]
        if [row.get("entry_id") for row in rows] != list(NORMAL_ENTRIES):
            raise ValueError("waiver evidence does not bind exactly V-S1 and V-S3")
        if [row.get("path") for row in evidence["accepted_campaigns"]] != [
                row.get("parent_manifest_path") for row in rows]:
            raise ValueError("waiver evidence is bound to different normal acceptance source identities")
        for reference, binding in zip(evidence["accepted_campaigns"], rows):
            parent_path = _regular(reference["path"])
            parent = json.loads(parent_path.read_text(encoding="utf-8"))
            runtime_reference = declared.get("accepted_runtime_configs", {}).get(str(parent_path), {})
            if (parent.get("campaign_id") != binding.get("parent_campaign_id")
                    or parent.get("implementation_git_commit") != binding.get("implementation_git_commit")
                    or parent.get("config_provenance", {}).get("sha256") != binding.get("config_sha256")
                    or runtime_reference.get("sha256") != binding.get("runtime_config_sha256")
                    or {str(child.get("provider")): child.get("run_id")
                        for child in parent.get("child_runs", [])} != binding.get("run_ids")):
                raise ValueError("waiver normal acceptance campaign identity changed")
