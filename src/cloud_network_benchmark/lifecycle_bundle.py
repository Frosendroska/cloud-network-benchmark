"""Closed source inventory, retrieval handoff and immutable bundle sealing."""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Mapping, Sequence

from .contracts.artifacts import ArtifactInput, ArtifactRecord, resolve_artifact_path
from .contracts.common import Evidence, FailureEvidence, StringEvidence, VmRole
from .contracts.validation import ValidatorInput
from .retrieval import RetrievalItem, RetrievalManifest, RetrievalResult, run_retrieval
from .admission import bounded_copy_handoff


def lifecycle_declarations(layout, *, mode, measurement_units, schedule_supplied: bool = False,
        build_observations: Sequence[Any] | None = None) -> list[ArtifactInput]:
    """Return existing layout declarations plus exact F09-produced local logs/builds."""
    declarations = layout.declarations_for_mode(mode, measurement_units, schedule_supplied=schedule_supplied)
    seen = {item.artifact_id for item in declarations}
    additions: list[ArtifactInput] = []
    identities = ({(item.role, item.tool) for item in build_observations
                  if item.identity_bytes is not None and item.artifact_id is not None}
        if build_observations is not None else
        {(role, tool) for role in ("vm_a", "vm_b") for tool in ("sockperf", "iperf3")})
    for role, tool in sorted(identities):
        artifact_id = f"f02r-{role}-{tool}-build"
        if artifact_id not in seen:
            additions.append(ArtifactInput(artifact_id=artifact_id,
                path=f"metadata/build/{role}-{tool}.identity", kind="build-identity",
                producer=role, unit_id=None, expectation="required"))
            seen.add(artifact_id)
    origins = ({(item.role, item.tool) for item in build_observations
                if getattr(item, "build_origin", "guest-source-build") == "controller-prebuilt"
                and getattr(item, "origin_proof_bytes", None) is not None
                and getattr(item, "origin_artifact_id", None) is not None}
        if build_observations is not None else set())
    for role, tool in sorted(origins):
        artifact_id = f"f02r-{role}-{tool}-origin"
        if artifact_id not in seen:
            additions.append(ArtifactInput(artifact_id=artifact_id,
                path=f"metadata/build/{role}-{tool}.origin.json", kind="build-origin",
                producer=role, unit_id=None, expectation="required"))
            seen.add(artifact_id)
    if origins and "f02r-controller-prebuilt-bundle" not in seen:
        additions.append(ArtifactInput(artifact_id="f02r-controller-prebuilt-bundle",
            path="metadata/build/controller-prebuilt-tools.tar.gz", kind="controller-prebuilt-bundle",
            producer="controller", unit_id=None, expectation="required"))
        seen.add("f02r-controller-prebuilt-bundle")
    if str(getattr(mode, "value", mode)) != "diagnostic_day":
        for unit in measurement_units:
            unit_id = unit.unit_id
            artifact_id = f"{unit_id}-sockperf-stdout"
            if artifact_id not in seen:
                additions.append(ArtifactInput(artifact_id=artifact_id,
                    path=f"measurements/{unit_id}/sockperf.stdout.log", kind="sockperf-log",
                    producer="vm_a", unit_id=unit_id, expectation="required"))
                seen.add(artifact_id)
    return [*declarations, *additions]


def _sha256(path: Path) -> tuple[int, str]:
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
            size += len(chunk)
    return size, digest.hexdigest()


def build_closed_inventory(*, identity: Mapping[str, Any], deployment_id: str,
                           remote_workspace: str, declarations: Sequence[ArtifactInput],
                           source_roots: Mapping[str, Path], source_vm_ids: Mapping[str, str],
                           measurement_ended_at: datetime, closure: Mapping[str, datetime],
                           timeout_seconds: float = 30.0,
                           controller_materialized_ids: Sequence[str] = ()) -> RetrievalManifest:
    """Inventory only actual closed files from both producer roots.

    Missing declarations are preserved as unavailable evidence. The caller must
    supply an observed stop/flush/exit closure time for each remote role.
    """
    workspace = PurePosixPath(remote_workspace)
    if not remote_workspace.startswith("/") or workspace.as_posix() != remote_workspace or ".." in workspace.parts:
        raise ValueError("remote workspace must be normalized absolute POSIX")
    if measurement_ended_at.tzinfo is None or measurement_ended_at.utcoffset() is None:
        raise ValueError("measurement end must be timezone-aware")
    if set(closure) != {"vm_a", "vm_b"}:
        raise ValueError("closure evidence must cover VM A and VM B")
    if set(source_roots) != {"vm_a", "vm_b"} or set(source_vm_ids) != {"vm_a", "vm_b"}:
        raise ValueError("source roots and VM identities must cover both roles")
    if any(t.tzinfo is None or t.utcoffset() is None or t < measurement_ended_at for t in closure.values()):
        raise ValueError("producer closure must be observed at or after measurement end")
    closed_at = max(closure.values())
    items: list[RetrievalItem] = []
    unavailable: dict[str, dict[str, str]] = {}
    controller_ids = set(controller_materialized_ids)
    for declaration in declarations:
        role = str(getattr(declaration.producer, "value", declaration.producer))
        if role == "controller" or declaration.artifact_id in controller_ids:
            continue
        if role not in source_roots:
            raise ValueError(f"unsupported producer role {role}")
        root = source_roots[role].resolve(strict=True)
        if root.is_symlink() or not root.is_dir():
            raise ValueError("producer root must be a real directory")
        if closure[role] < measurement_ended_at:
            unavailable[declaration.artifact_id] = {"role": role, "path": declaration.path or declaration.path_template or "unknown", "reason": "producer closure was not observed"}
            continue
        concrete: list[tuple[str, str, Path]] = []
        if declaration.path is not None:
            path = root / declaration.path
            if path.is_file() and not path.is_symlink():
                concrete.append((declaration.artifact_id, declaration.path, path))
            else:
                unavailable[declaration.artifact_id] = {"role": role, "path": declaration.path, "reason": "declared source file is absent or not a regular file"}
        else:
            template = declaration.path_template
            if template is None or template.count("{chunk_id}") != 1:
                raise ValueError("dynamic declaration requires one chunk_id template")
            parent = PurePosixPath(template).parent
            name = PurePosixPath(template).name
            prefix, suffix = name.split("{chunk_id}")
            folder = root / str(parent)
            if folder.is_dir():
                for candidate in sorted(folder.iterdir()):
                    item_name = candidate.name
                    if candidate.is_file() and not candidate.is_symlink() and item_name.startswith(prefix) and item_name.endswith(suffix):
                        chunk = item_name[len(prefix):len(item_name)-len(suffix) if suffix else None]
                        if chunk and all(c.isalnum() or c in "._-" for c in chunk):
                            concrete.append((f"{declaration.artifact_id}-{chunk}", template.replace("{chunk_id}", chunk), candidate))
            if not concrete:
                unavailable[declaration.artifact_id] = {"role": role, "path": template, "reason": "no closed concrete chunk files were observed"}
        for artifact_id, rel, path in concrete:
            size, digest = _sha256(path)
            remote_path = str(workspace / rel)
            items.append(RetrievalItem(
                artifact_id=artifact_id, deployment_id=deployment_id,
                source_vm=source_vm_ids[role], source_role=role,
                source_path=remote_path, destination_path=rel, kind=declaration.kind,
                unit_id=(artifact_id[len(declaration.artifact_id)+1:] if declaration.path_template else declaration.unit_id),
                expectation=declaration.expectation, closed=True, expected_size_bytes=size,
                expected_sha256=digest, timeout_seconds=timeout_seconds,
            ))
    return RetrievalManifest(
        identity=dict(identity), deployment_id=deployment_id, remote_workspace=remote_workspace,
        declarations=list(declarations), items=items, unavailable_items=unavailable,
        measurement_ended_at=measurement_ended_at, producers_closed_at=closed_at,
        closure_evidence="observed producer stop/flush/exit for both VM roles",
    )


def build_remote_closed_inventory(*, identity: Mapping[str, Any], deployment_id: str,
        remote_workspace: str, declarations: Sequence[ArtifactInput],
        remote_files: Mapping[str, Sequence[Mapping[str, Any]]], source_vm_ids: Mapping[str, str],
        measurement_ended_at: datetime, closure: Mapping[str, datetime],
        timeout_seconds: float = 30.0,
        controller_materialized_ids: Sequence[str] = ()) -> RetrievalManifest:
    """Build a retrieval manifest only from observed remote inventory rows."""
    workspace = PurePosixPath(remote_workspace)
    if (not remote_workspace.startswith("/") or workspace.as_posix() != remote_workspace
            or ".." in workspace.parts):
        raise ValueError("remote workspace must be normalized absolute POSIX")
    if measurement_ended_at.tzinfo is None or measurement_ended_at.utcoffset() is None:
        raise ValueError("measurement end must be timezone-aware")
    if set(closure) != {"vm_a", "vm_b"} or set(remote_files) != {"vm_a", "vm_b"} or set(source_vm_ids) != {"vm_a", "vm_b"}:
        raise ValueError(f"remote inventory, producer closure and VM identities must cover both roles: {set(remote_files)}, {set(closure)}, {set(source_vm_ids)}")
    if any(value.tzinfo is None or value.utcoffset() is None or value < measurement_ended_at
           for value in closure.values()):
        raise ValueError("producer closure must be observed at or after measurement end")
    by_role: dict[str, dict[str, Mapping[str, Any]]] = {}
    for role, rows in remote_files.items():
        by_path: dict[str, Mapping[str, Any]] = {}
        for row in rows:
            if not isinstance(row, Mapping) or set(row) != {"path", "size_bytes", "sha256"}:
                raise ValueError("remote inventory row must contain observed path, size and SHA-256")
            rel = row["path"]
            if (not isinstance(rel, str) or not rel or PurePosixPath(rel).is_absolute()
                    or PurePosixPath(rel).as_posix() != rel or ".." in PurePosixPath(rel).parts
                    or isinstance(row["size_bytes"], bool) or not isinstance(row["size_bytes"], int)
                    or row["size_bytes"] < 0 or not re.fullmatch(r"[a-f0-9]{64}", str(row["sha256"]))):
                raise ValueError("remote inventory row is malformed")
            if rel in by_path:
                raise ValueError("remote inventory paths must be unique")
            by_path[rel] = row
        by_role[role] = by_path
    items: list[RetrievalItem] = []
    unavailable: dict[str, dict[str, str]] = {}
    controller_ids = set(controller_materialized_ids)
    effective_declarations = [
        (ArtifactInput.model_validate({**item.model_dump(mode="python"), "producer":"controller"})
         if item.artifact_id in controller_ids else item)
        for item in declarations]
    remote_declarations = [item for item in effective_declarations if item.producer != "controller"]
    declaration_ids = [item.artifact_id for item in remote_declarations]
    if len(set(declaration_ids)) != len(declaration_ids):
        raise ValueError("remote artifact declarations must have unique IDs")
    for declaration in remote_declarations:
        role = str(getattr(declaration.producer, "value", declaration.producer))
        if role not in by_role:
            raise ValueError(f"unsupported producer role {role}")
        concrete: list[tuple[str, str, str | None, Mapping[str, Any]]] = []
        if declaration.path is not None:
            row = by_role[role].get(declaration.path)
            if row is not None:
                concrete.append((declaration.artifact_id, declaration.path, declaration.unit_id, row))
            else:
                unavailable[declaration.artifact_id] = {"role":role, "path":declaration.path,
                    "reason":"declared file was absent from the closed remote inventory"}
        else:
            template = declaration.path_template
            if template is None or template.count("{chunk_id}") != 1:
                raise ValueError("dynamic declaration requires exactly one chunk_id template")
            parent, name = PurePosixPath(template).parent, PurePosixPath(template).name
            prefix, suffix = name.split("{chunk_id}")
            for rel, row in sorted(by_role[role].items()):
                path = PurePosixPath(rel)
                item_name = path.name
                if path.parent == parent and item_name.startswith(prefix) and item_name.endswith(suffix):
                    chunk = item_name[len(prefix):len(item_name)-len(suffix) if suffix else None]
                    if chunk and all(char.isalnum() or char in "._-" for char in chunk):
                        concrete.append((f"{declaration.artifact_id}-{chunk}", rel, chunk, row))
            if not concrete:
                unavailable[declaration.artifact_id] = {"role":role, "path":template,
                    "reason":"no concrete declared chunk file was present in the closed remote inventory"}
        for artifact_id, rel, unit_id, row in concrete:
            items.append(RetrievalItem(artifact_id=artifact_id, deployment_id=deployment_id,
                source_vm=source_vm_ids[role], source_role=role,
                source_path=str(workspace / rel), destination_path=rel, kind=declaration.kind,
                unit_id=unit_id, expectation=declaration.expectation, closed=True,
                expected_size_bytes=row["size_bytes"], expected_sha256=row["sha256"],
                timeout_seconds=timeout_seconds))
    closed_at = max(closure.values())
    unresolved_required = [item.artifact_id for item in remote_declarations
        if item.expectation == "required" and item.artifact_id in unavailable]
    if unresolved_required:
        raise ValueError(f"required closed remote artifacts are unavailable: {sorted(unresolved_required)}")
    unresolved = [item.artifact_id for item in remote_declarations
        if not any(concrete.artifact_id == item.artifact_id or
            (item.path_template is not None and concrete.artifact_id.startswith(item.artifact_id + "-"))
            for concrete in items) and item.artifact_id not in unavailable]
    if unresolved:
        raise ValueError(f"remote declarations have no inventory resolution: {sorted(unresolved)}")
    return RetrievalManifest(identity=dict(identity), deployment_id=deployment_id,
        remote_workspace=remote_workspace, declarations=effective_declarations, items=items,
        unavailable_items=unavailable, measurement_ended_at=measurement_ended_at,
        producers_closed_at=closed_at,
        closure_evidence="observed F03/F04 exit, flush and bounded remote actual-file inventories for both VM roles")


def retry_failed_items(result: RetrievalResult, *, already_retried: Sequence[str]) -> tuple[str, ...]:
    """Return only failed concrete IDs not already attempted twice."""
    attempted_twice = {item.artifact_id for item in result.attempts if item.attempt >= 2}
    already = set(already_retried) | attempted_twice
    failed = {record.artifact_id for record in result.records if record.retrieval_state == "failed"}
    failed.update(str(item.get("artifact_id")) for item in result.failures if item.get("artifact_id"))
    return tuple(sorted(item for item in failed if item not in already))


def retry_manifest(manifest: RetrievalManifest, artifact_ids: Sequence[str]) -> RetrievalManifest:
    ids = set(artifact_ids)
    if len(ids) != len(artifact_ids):
        raise ValueError("retry artifact identities must be unique")
    selected = [item for item in manifest.items if item.artifact_id in ids]
    if {item.artifact_id for item in selected} != ids:
        raise ValueError("retry may select only concrete declared retrieval items")
    if not selected:
        raise ValueError("retry must contain at least one failed concrete item")
    selected_bases = set()
    for item in selected:
        exact = next((d.artifact_id for d in manifest.declarations
                      if d.producer != "controller" and item.artifact_id == d.artifact_id), None)
        base = exact or next((d.artifact_id for d in manifest.declarations
                     if d.producer != "controller" and item.artifact_id.startswith(d.artifact_id + "-")), None)
        if base is None:
            raise ValueError("retry item has no matching remote declaration")
        selected_bases.add(base)
    declarations = [d for d in manifest.declarations
                    if d.producer == "controller" or d.artifact_id in selected_bases]
    unavailable = {key: value for key, value in manifest.unavailable_items.items()
                   if key in selected_bases and key not in {item.artifact_id for item in selected}}
    return RetrievalManifest.model_validate({
        **manifest.model_dump(mode="json"),
        "declarations": [item.model_dump(mode="json") for item in declarations],
        "items": [item.model_dump(mode="json") for item in selected],
        "unavailable_items": unavailable,
    })


def retrieve_closed_bundle(*, connection: Any, manifest: RetrievalManifest, runner: Any,
                           filesystem: Path, deadline: Any,
                           retry_admission: Callable[[RetrievalItem], bool],
                           transfer_admission: Callable[[RetrievalItem, int], bool] | None = None,
                           consume_retry: Callable[[str], bool] | None = None,
                           reservation_id: str, provider_trigger: datetime,
                           retry_seconds: float, now_utc: Callable[[], datetime],
                           clock: Callable[[], float],
                           already_retried: Sequence[str] = (),
                           compressed_transfer: bool = False) -> RetrievalResult:
    """Retrieve once, then re-admit and retry each failed concrete item once.

    Each F02 call is explicitly limited to one attempt. F09 makes a fresh
    admission decision immediately before each retry and passes only that
    failed item to the second call. The same original RemoteDeadline is used
    throughout, so the cleanup reserve is not reset between rounds.
    """
    first = run_retrieval(connection, manifest, runner, filesystem, deadline=deadline,
                          clock=clock, max_attempts=1, transfer_admission=transfer_admission,
                          compressed_transfer=compressed_transfer)
    merged = first
    consumed = set(already_retried)
    # Without a durable consumer, refuse retries rather than allow repeated
    # finalization to obtain another transfer attempt.
    retry_ids = retry_failed_items(first, already_retried=tuple(consumed)) if consume_retry is not None else ()
    if transfer_admission is not None:
        attempted = {entry.artifact_id for entry in first.attempts}
        retry_ids = tuple(artifact_id for artifact_id in retry_ids if artifact_id in attempted)
    if any(action.result.get("outcome") == "interrupted" for action in first.actions):
        retry_ids = ()
    for artifact_id in retry_ids:
        item = next((candidate for candidate in manifest.items if candidate.artifact_id == artifact_id), None)
        if item is None:
            continue
        handoff = bounded_copy_handoff(reservation_id=reservation_id,
            cap_end=deadline.cap_expires_at, provider_trigger=provider_trigger,
            now=now_utc(), cleanup_seconds=deadline.cleanup_reserve_seconds,
            retry_seconds=retry_seconds, failed_artifact_ids=(artifact_id,),
            already_retried=tuple(consumed))
        if artifact_id not in handoff.retry_artifact_ids:
            continue
        try:
            admitted = retry_admission(item)
        except Exception:
            admitted = False
        if not admitted:
            continue
        try:
            consumed_now = consume_retry(artifact_id) if consume_retry is not None else False
        except Exception:
            consumed_now = False
        if not consumed_now:
            continue
        consumed.add(artifact_id)
        one_item = retry_manifest(manifest, (artifact_id,))
        second = run_retrieval(connection, one_item, runner, filesystem, deadline=deadline,
                               clock=clock, max_attempts=1, attempt_offset=1,
                               transfer_admission=transfer_admission,
                               compressed_transfer=compressed_transfer)
        attempts = [*merged.attempts, *second.attempts]
        by_id = {record.artifact_id: record for record in merged.records}
        by_id.update({record.artifact_id: record for record in second.records})
        merged = RetrievalResult(
            complete=False,
            cleanup_required=True,
            actions=[*merged.actions, *second.actions],
            retrieved=list(dict.fromkeys([*merged.retrieved, *second.retrieved])),
            integrity={**merged.integrity, **second.integrity},
            records=list(by_id.values()), failures=[*merged.failures, *second.failures],
            attempts=attempts, failure=merged.failure or second.failure,
        )
    verified = {record.artifact_id for record in merged.records
                if record.retrieval_state == "verified" and record.closed}
    required = [declaration for declaration in manifest.declarations
                if declaration.producer != "controller" and declaration.expectation == "required"]
    complete = bool(required) and all(
        declaration.artifact_id not in manifest.unavailable_items
        and (concrete := [candidate.artifact_id for candidate in manifest.items
                          if candidate.artifact_id == declaration.artifact_id
                          or (declaration.path_template is not None
                              and candidate.artifact_id.startswith(declaration.artifact_id + "-"))])
        and all(artifact_id in verified for artifact_id in concrete)
        for declaration in required)
    return RetrievalResult.model_validate({**merged.model_dump(mode="python"),
        "complete": complete and deadline.remaining(clock, cleanup=True) > 0})


def retrieve_closed_bundle_with_ledger(*, ledger: Any, reservation_id: str,
        recovery_path: Path, allowance: Any, **kwargs: Any) -> RetrievalResult:
    """Use the reserved F11 fit and durable attempt journal for final-copy retry.

    The ledger check runs immediately before each concrete artifact retry. The
    journal consumer fsyncs the attempt identity before the second transfer;
    repeated finalization therefore cannot obtain a third attempt.
    """
    from .orchestration import SavedLifecycleRecovery, consume_retry_attempt

    # A prior invocation may have durably consumed the second transfer and
    # then lost the controller before recording its result. Re-running the
    # first copy would be a third transfer in disguise, so fail closed and
    # preserve the unknown artifact state for explicit recovery.
    recovery_path = Path(recovery_path)
    if recovery_path.is_symlink() or not recovery_path.is_file():
        raise ValueError("retry journal must be a regular non-symlink file")
    recovery = SavedLifecycleRecovery.validate_unique(
        json.loads(recovery_path.read_text(encoding="utf-8")))
    manifest = kwargs["manifest"]
    prefix = f"{manifest.deployment_id}:"
    consumed_keys = {key for key in recovery.retry_consumed_ids if key.startswith(prefix)}
    consumed = {key[len(prefix):] for key in consumed_keys}
    items = manifest.items
    if consumed.intersection(item.artifact_id for item in items):
        return RetrievalResult(complete=False, cleanup_required=True,
            failures=[{"artifact_id": artifact_id,
                "reason": "a prior retry was durably consumed; transfer state is unknown"}
                for artifact_id in sorted(consumed.intersection(item.artifact_id for item in items))],
            failure=None)

    def admitted(_item: RetrievalItem) -> bool:
        decision = ledger.check_stage_fit(reservation_id, stage="retrieval", remaining=allowance)
        return getattr(decision, "eligible", None) is True

    reservation = ledger.inspect()["reservations"].get(reservation_id)
    if reservation is None:
        raise ValueError("retrieval reservation is unavailable")
    if reservation.get("execution_scope") == "paid_request":
        provider = kwargs["connection"].provider
        if provider not in reservation.get("result_transfer", {}):
            raise ValueError("paid result-transfer allowance is unavailable")
        if not callable(getattr(kwargs["runner"], "run_bounded_copy", None)):
            raise ValueError("paid bounded result-transfer runner is unavailable")

        def charge(item: RetrievalItem, attempt: int) -> bool:
            identity = f"{manifest.deployment_id}:{item.artifact_id}:{attempt}"
            return ledger.debit_result_transfer(reservation_id, provider=provider,
                attempt_id=identity, maximum_payload_bytes=item.expected_size_bytes)

        kwargs["transfer_admission"] = charge

    kwargs["already_retried"] = tuple(consumed)
    kwargs["reservation_id"] = reservation_id
    return retrieve_closed_bundle(**kwargs, retry_admission=admitted,
        consume_retry=lambda artifact_id: consume_retry_attempt(
            recovery_path, f"{manifest.deployment_id}:{artifact_id}"))


def save_validator_input(path: Path, value: ValidatorInput) -> ValidatorInput:
    """Persist and strictly reparse the exact input used for F08 validation."""
    if path.exists() or path.is_symlink():
        raise FileExistsError("validator input destination must be exclusive")
    validated = ValidatorInput.model_validate(value.model_dump(mode="python"))
    payload = validated.model_dump_json(indent=2).encode("utf-8") + b"\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(payload); stream.flush(); os.fsync(stream.fileno())
    return ValidatorInput.model_validate_json(path.read_text(encoding="utf-8"))


def finalize_validation(*, root: Path, validator_input_path: Path, value: ValidatorInput,
                        evaluated_at: datetime, peers: Sequence[ValidatorInput] = (),
                        peer_results: Sequence[Any] = ()) -> tuple[Any, str, str, dict[str, str]]:
    """Validate the persisted strict input, persist result/summary, then seal."""
    result, summary = persist_validation(root=root, validator_input_path=validator_input_path,
        value=value, evaluated_at=evaluated_at, peers=peers, peer_results=peer_results)
    digest, hashes = seal_bundle(root)
    return result, summary, digest, hashes


def persist_validation(*, root: Path, validator_input_path: Path, value: ValidatorInput,
                       evaluated_at: datetime, peers: Sequence[ValidatorInput] = (),
                       peer_results: Sequence[Any] = ()) -> tuple[Any, str]:
    """Persist and validate one input without sealing its public bundle.

    Multi-provider lifecycle finalization must write every result and manifest
    projection before any immutable bundle is sealed. The caller owns the final
    all-provider seal barrier.
    """
    from .summaries import summarize_validation
    from .validation import evaluate_comparison, validate_bundle
    saved = save_validator_input(validator_input_path, value)
    result = validate_bundle(saved, evaluated_at=evaluated_at)
    if peers or peer_results:
        if len(peers) != len(peer_results):
            raise ValueError("peer inputs and validation results must match")
        compared = evaluate_comparison([*peers, saved], [*peer_results, result])
        result = compared[saved.identity.run_id]
    result_path = resolve_artifact_path(root, "validation/result.json")
    summary_path = resolve_artifact_path(root, "validation/summary.txt")
    if result_path.exists() or summary_path.exists():
        raise FileExistsError("validation outputs must be written before sealing and cannot be overwritten")
    result_path.parent.mkdir(parents=True, exist_ok=True)
    summary_path.parent.mkdir(parents=True, exist_ok=True)
    _write_exclusive(result_path, result.model_dump_json(indent=2).encode("utf-8") + b"\n")
    summary = summarize_validation(result)
    _write_exclusive(summary_path, summary.encode("utf-8"))
    return result, summary


def _quality_snapshot_paths(value: ValidatorInput, child_root: Path,
        records: Sequence[ArtifactRecord]) -> dict[str, Any]:
    """Point relocated CAL inputs at their exact copied snapshot artifacts."""
    by_id: dict[str, list[ArtifactRecord]] = {}
    for record in records:
        by_id.setdefault(record.artifact_id, []).append(record)

    def snapshot_path(artifact_id: str) -> str:
        matches = by_id.get(artifact_id, [])
        if len(matches) != 1:
            raise ValueError(f"derived CAL input requires one exact {artifact_id} artifact record")
        record = matches[0]
        if record.retrieval_state != "verified":
            raise ValueError(f"derived CAL {artifact_id} artifact is not verified")
        return str(resolve_artifact_path(child_root, record.path))

    updates: dict[str, Any] = {
        "config_snapshot_path": snapshot_path("config_snapshot"),
        "resolved_snapshot_path": snapshot_path("resolved_snapshot"),
    }
    if value.schedule_snapshot_path.value is not None:
        updates["schedule_snapshot_path"] = Evidence[str](
            value=snapshot_path("schedule_snapshot"))
    return updates


def recommend_calibration_common_n(results: Sequence[Any], *,
        validator_inputs: Sequence[ValidatorInput] = (),
        cal_quality_policy_source: Mapping[str, str] | None = None,
        quality_output_root: Path | None = None):
    """Recommend N; optionally revalidate CAL inputs into a separate evidence root."""
    from .calibration import select_common_n
    from .contracts.validation import ValidationResult
    from .validation import validate_bundle
    validated = [ValidationResult.model_validate(item) for item in results]
    if cal_quality_policy_source is not None:
        if not validator_inputs or quality_output_root is None:
            raise ValueError("CAL quality revalidation requires ValidatorInputs and a new output root")
        from .acceptance_review import _cal_quality_policy
        _cal_quality_policy(cal_quality_policy_source)
        by_run = {item.identity.run_id: item for item in validator_inputs}
        if len(by_run) != len(validator_inputs) or not set(by_run) <= {item.run_id for item in validated}:
            raise ValueError("CAL quality ValidatorInputs must uniquely match supplied result identities")
        partial_run_ids = {str(item.run_id) for item in validated
            if str(item.validation_status.data_validity) != "valid"}
        if not partial_run_ids <= set(by_run):
            raise ValueError("every partial CAL result requires its materialized ValidatorInput")
        requested_output_root = Path(quality_output_root).expanduser()
        if requested_output_root.name in {"", ".", ".."}:
            raise ValueError("CAL quality output root must name a new directory")
        output_parent = requested_output_root.parent.resolve(strict=True)
        output_root = output_parent / requested_output_root.name
        if output_root.exists() or output_root.is_symlink():
            raise FileExistsError("CAL quality output root must be a new path")
        source_roots = [Path(item.child_result_root).resolve(strict=True) for item in by_run.values()]
        for source_root in source_roots:
            if (output_root == source_root or output_root.is_relative_to(source_root)
                    or source_root.is_relative_to(output_root)):
                raise ValueError("CAL quality output must be isolated from every original child result root")
        output_root.mkdir(parents=True, mode=0o700)
        from .bootstrap import BuildObservation
        from .acquisition import _parse_build_identity
        from .contracts.common import VmRole
        from .paths import atomic_write_json
        from .manifests import ChildRunManifest
        from .contracts.artifacts import ArtifactRecord
        import shutil
        from datetime import datetime, timezone
        for index, result in enumerate(validated):
            value = by_run.get(result.run_id)
            if value is None:
                if str(result.validation_status.data_validity) != "valid":
                    raise ValueError("a partial CAL result requires its materialized ValidatorInput")
                continue
            if value.mode != "calibration" or value.identity.run_id != result.run_id:
                raise ValueError("CAL quality ValidatorInput differs from the saved calibration result")
            builds = []
            for record in value.artifact_records:
                if record.kind != "build-identity":
                    continue
                record.verify_materialized_file(Path(value.child_result_root))
                raw = resolve_artifact_path(Path(value.child_result_root), record.path).read_bytes()
                identity = _parse_build_identity(raw)
                builds.append(BuildObservation(role=str(record.producer), tool=str(identity["tool"]),
                    source_reference=str(identity["source_reference"]), source_sha256=str(identity["source_sha256"]),
                    compiler_version=str(identity["compiler_version"]), binary_path=str(identity["binary_path"]),
                    binary_version=str(identity["binary_version"]), binary_sha256=str(identity["binary_sha256"]),
                    capabilities=str(identity["capabilities"]).split(","), artifact_id=record.artifact_id,
                    upstream_commit=str(identity["upstream_commit"]), patch_path=str(identity["patch_path"]),
                    patch_sha256=str(identity["patch_sha256"]), build_configuration=str(identity["build_configuration"]),
                    observation_capability=str(identity["observation_capability"]),
                    observation_semantics=str(identity["observation_semantics"]), identity_bytes=raw.decode("utf-8")))
            mappings = []
            for timing in value.timings:
                for mapping in timing.clock_mappings:
                    if mapping not in mappings:
                        mappings.append(mapping)
            bound, _sources, unavailable = bind_retrieved_acquisition_sources(value=value,
                child_root=Path(value.child_result_root), source_artifact_records=value.artifact_records,
                build_evidence=builds,
                receiver_command_evidence=[command for command in value.commands if command.producer == VmRole.VM_B],
                clock_mappings=mappings, cal_quality_policy_source=cal_quality_policy_source)
            if any(not message.startswith(
                    "bounded all-stream zero-byte terminal tail excluded from support: ")
                    for message in unavailable.values()):
                raise ValueError("CAL quality source replay has an unrelated or unsupported acquisition gap")
            source_root = Path(value.child_result_root).resolve(strict=True)
            run_root = output_root / "runs" / result.run_id
            if (run_root == source_root or run_root.is_relative_to(source_root)
                    or source_root.is_relative_to(run_root)):
                raise ValueError("CAL quality output must be isolated from the original child result root")
            for current, dirs, files in os.walk(source_root, followlinks=False):
                for name in [*dirs, *files]:
                    if (Path(current) / name).is_symlink():
                        raise ValueError("source child result root contains a symlink")
            run_root.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            def omit_prior_validation(directory: str, names: list[str]) -> set[str]:
                return {"validation"} if Path(directory) == source_root and "validation" in names else set()
            shutil.copytree(source_root, run_root,
                ignore=omit_prior_validation, symlinks=False)
            copied_child = output_root / "manifests" / f"{result.run_id}.json"
            copied_child.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            original_child_input = Path(value.child_manifest_path).expanduser()
            if original_child_input.is_symlink():
                raise ValueError("source child manifest must not be a symlink")
            original_child = original_child_input.resolve(strict=True)
            shutil.copyfile(original_child, copied_child)
            copied_child.chmod(0o600)
            prior_child = ChildRunManifest.model_validate_json(copied_child.read_text(encoding="utf-8"))
            projected_records = {(item.artifact_id, item.path, item.unit_id): item
                for item in bound.artifact_records}
            changed_timing_records = []
            from .contracts.common import Evidence, StringEvidence
            for timing in bound.timings:
                previous = next((item for item in value.timings if item.unit_id == timing.unit_id), None)
                if previous == timing:
                    continue
                record = next((item for item in value.artifact_records
                    if item.kind == "measurement_timing" and item.unit_id == timing.unit_id
                    and item.retrieval_state == "verified"), None)
                if record is None:
                    raise ValueError("quality-projected timing lacks a verified saved timing artifact")
                record.verify_materialized_file(source_root)
                timing_path = resolve_artifact_path(run_root, record.path)
                atomic_write_json(timing_path, [timing.model_dump(mode="json")])
                size, digest = _sha256(timing_path)
                updated = record.model_copy(update={"size_bytes": Evidence[int](value=size),
                    "sha256": StringEvidence(value=digest)})
                updated = ArtifactRecord.model_validate(updated.model_dump(mode="python"))
                projected_records[(record.artifact_id, record.path, record.unit_id)] = updated
                changed_timing_records.append(updated)
            snapshot_paths = _quality_snapshot_paths(bound, run_root,
                list(projected_records.values()))
            bound = ValidatorInput.model_validate({**bound.model_dump(mode="python"),
                "child_manifest_path": str(copied_child), "child_result_root": str(run_root),
                **snapshot_paths,
                "artifact_records": [item.model_dump(mode="python") for item in projected_records.values()]})
            manifest_units = {unit.unit_id for unit in prior_child.measurement_units}
            manifest_timings = [timing for timing in bound.timings if timing.unit_id in manifest_units]
            manifest_records = [record for record in bound.artifact_records
                if record.unit_id is None or record.unit_id in manifest_units]
            # This is a derived validation projection, not an update to the
            # immutable lifecycle child. Validate and write a fresh typed view;
            # the canonical runtime updater correctly refuses to replace its
            # already-bound timing sources.
            derived_child = ChildRunManifest.model_validate({
                **prior_child.model_dump(mode="python"),
                "timings": [item.model_dump(mode="python") for item in manifest_timings],
                "artifact_records": [item.model_dump(mode="python") for item in manifest_records],
                "updated_at": max(datetime.now(timezone.utc), prior_child.updated_at),
            })
            atomic_write_json(copied_child, derived_child.model_dump(mode="json"))
            source_manifest_sha = hashlib.sha256(original_child.read_bytes()).hexdigest()
            source_input_sha = hashlib.sha256(json.dumps(value.model_dump(mode="json"),
                sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
            projection_path = run_root / "quality-revalidation.json"
            validator_path = run_root / "validation" / "input.json"
            revised, _summary = persist_validation(root=run_root, validator_input_path=validator_path,
                value=bound, evaluated_at=result.evaluated_at)
            from .paths import write_exclusive
            revised_result_path = run_root / "validation" / "result.json"
            write_exclusive(projection_path, (json.dumps({
                "schema_version": 1,
                "policy_source": dict(cal_quality_policy_source),
                "source_child_manifest_sha256": source_manifest_sha,
                "source_validator_input_sha256": source_input_sha,
                "source_validation_result_sha256": hashlib.sha256(json.dumps(
                    result.model_dump(mode="json"), sort_keys=True,
                    separators=(",", ":")).encode("utf-8")).hexdigest(),
                "derived_child_manifest_sha256": hashlib.sha256(copied_child.read_bytes()).hexdigest(),
                "derived_validator_input_sha256": hashlib.sha256(validator_path.read_bytes()).hexdigest(),
                "derived_validation_result_sha256": hashlib.sha256(revised_result_path.read_bytes()).hexdigest(),
                "derived_artifact_records": [item.model_dump(mode="json") for item in changed_timing_records],
            }, indent=2, sort_keys=True) + "\n").encode("utf-8"))
            validated[index] = revised
    return select_common_n(validated, cal_quality_policy_source=cal_quality_policy_source)


def bind_retrieved_acquisition_sources(*, value: ValidatorInput,
        child_root: Path, source_artifact_records: Sequence[ArtifactRecord],
        build_evidence: Sequence[Any], receiver_command_evidence: Sequence[Any],
        clock_mappings: Sequence[Any],
        cal_quality_policy_source: Mapping[str, str] | None = None
        ) -> tuple[ValidatorInput, tuple[Any, ...], dict[str, str]]:
    """Bind verified raw sources and the nearest actual producer clock map.

    Clock anchors come from the retrieved observation stream; the selected
    clock map comes from a retrieved, verified F04 clock artifact. Missing or
    ambiguous anchors/maps remain unavailable and are never synthesized.
    """
    from datetime import datetime, timezone
    from .acquisition import bind_acquisition_sources, iter_source_windows, parse_observation_stream
    from .contracts.common import Evidence
    from .contracts.measurements import AcquisitionSource, MeasurementTiming

    quality_tail_limits: dict[str, int] = {}
    if cal_quality_policy_source is not None:
        if value.mode != "calibration":
            raise ValueError("CAL quality tail policy is only valid for calibration acquisition replay")
        from .acceptance_review import cal_quality_tail_limit_us
        quality_tail_limits = {unit.unit_id: cal_quality_tail_limit_us(
            cal_quality_policy_source, unit.measured_seconds) for unit in value.measurement_units}

    records = list(source_artifact_records)
    by_key = {(record.artifact_id, record.path, record.unit_id): record for record in records}
    by_id = {record.artifact_id: record for record in records}
    if len(by_id) != len(records):
        raise ValueError("source artifact IDs must be unique within one deployment projection")
    if len(by_key) != len(records):
        raise ValueError("source artifact records contain duplicate concrete identities")
    sources = bind_acquisition_sources(child_root=child_root, run_identity=value.identity,
        commands=value.commands, receiver_command_evidence=receiver_command_evidence,
        build_evidence=build_evidence, source_artifact_records=records,
        clock_mappings=clock_mappings)
    selected: list[tuple[Any, str, Any, list[Any]]] = []
    unavailable: dict[str, str] = {}
    for source in sources:
        log = next((record for record in records if record.artifact_id == source.log_artifact_id
                    and record.path == source.log_path and record.retrieval_state == "verified"), None)
        if log is None:
            unavailable[source.log_artifact_id] = "verified source log record is missing"
            continue
        try:
            log.verify_materialized_file(child_root)
            anchor_utc = None
            with resolve_artifact_path(child_root, log.path).open("rb") as stream:
                for parsed in parse_observation_stream(stream):
                    row = parsed.value
                    if (row.get("record_kind") == "clock_anchor" and row.get("invocation_id") == source.invocation_id
                            and row.get("tool") == source.tool
                            and row.get("cookie") == source.session_id):
                        anchor_utc = datetime.fromtimestamp(int(row["realtime_ns"]) / 1_000_000_000,
                                                            tz=timezone.utc)
                        break
        except (OSError, ValueError, KeyError, TypeError, OverflowError):
            anchor_utc = None
        if anchor_utc is None:
            unavailable[source.log_artifact_id] = "matching native clock anchor is absent or malformed"
            continue
        role = str(getattr(source.producer, "value", source.producer))
        candidates = [mapping for mapping in clock_mappings
                      if str(getattr(mapping.vm_role, "value", mapping.vm_role)) == role
                      and mapping.estimated_error_ms.value is not None
                      and mapping.estimated_error_ms.value <= 100.0]
        if not candidates:
            unavailable[source.log_artifact_id] = "no bounded clock mapping for the source producer"
            continue
        candidates.sort(key=lambda mapping: abs((mapping.utc_timestamp - anchor_utc).total_seconds()))
        if len(candidates) > 1 and abs((candidates[0].utc_timestamp - anchor_utc).total_seconds()) == abs((candidates[1].utc_timestamp - anchor_utc).total_seconds()):
            unavailable[source.log_artifact_id] = "clock mapping selection is ambiguous"
            continue
        native_records = [by_id.get(artifact_id) for artifact_id in source.native_artifact_ids]
        unit_id = next((record.unit_id for record in native_records if record and record.unit_id), log.unit_id)
        if unit_id is None:
            unavailable[source.log_artifact_id] = "source has no exact measurement unit identity"
            continue
        try:
            replay_commands: dict[tuple[Any, ...], Any] = {}
            for command in (*value.commands, *receiver_command_evidence):
                action_id = command.request.get("action_id")
                key = (action_id, command.deployment_id, command.unit_id)
                previous = replay_commands.get(key)
                if previous is not None and previous.model_dump(mode="json") != command.model_dump(mode="json"):
                    raise ValueError("duplicate acquisition command identity has contradictory evidence")
                replay_commands[key] = command
            windows = list(iter_source_windows(child_root, source, records,
                tuple(replay_commands.values()), build_evidence, clock_mappings=clock_mappings,
                max_terminal_zero_tail_us=(quality_tail_limits.get(unit_id)
                    if source.tool == "iperf3" else None)))
            for window in windows:
                if window.kind == "receiver_terminal_zero_tail_unsupported":
                    unavailable[source.log_artifact_id] = (
                        f"bounded all-stream zero-byte terminal tail excluded from support: "
                        f"{max(0, window.end_earliest_ns - window.start_earliest_ns) // 1000} us")
        except (OSError, ValueError, KeyError, TypeError, OverflowError) as exc:
            unavailable[source.log_artifact_id] = f"verified acquisition replay failed: {exc}"
            continue
        selected.append((source, unit_id, candidates[0], windows))

    units_by_id = {unit.unit_id: unit for unit in value.measurement_units}
    timing_windows: dict[str, list[tuple[Any, Any, Any, list[Any]]]] = {}
    for source, unit_id, mapping, windows in selected:
        timing_windows.setdefault(unit_id, []).append((source, mapping, windows, []))

    def central_utc(mapping: Any, nanoseconds: int) -> datetime:
        return mapping.utc_timestamp + timedelta(
            seconds=nanoseconds / 1_000_000_000 - mapping.monotonic_seconds)

    def sockperf_record(source: Any, window: Any) -> Mapping[str, Any]:
        log = next(record for record in records if record.artifact_id == source.log_artifact_id
                   and record.path == source.log_path and record.retrieval_state == "verified")
        log.verify_materialized_file(child_root)
        with resolve_artifact_path(child_root, log.path).open("rb") as stream:
            for parsed in parse_observation_stream(stream):
                if parsed.byte_offset == window.source_byte_offset:
                    row = parsed.value
                    if (row.get("record_kind") != "probe_window"
                            or row.get("invocation_id") != source.invocation_id
                            or row.get("tool") != source.tool or row.get("boot_id") != source.boot_id
                            or row.get("clock") != source.clock_domain):
                        raise ValueError("verified Sockperf source window identity changed during replay")
                    return row
        raise ValueError("verified Sockperf probe window offset is missing from its source log")

    projected_bounds: dict[str, tuple[datetime, datetime]] = {}
    for unit_id, rows in timing_windows.items():
        unit = units_by_id.get(unit_id)
        if unit is None:
            unavailable[unit_id] = "verified source has no declared measurement unit"
            continue
        eligible = []
        for source, mapping, windows, _unused in rows:
            if source.tool == "iperf3" and unit.kind != "probe_chunk":
                actual = [item for item in windows if item.omitted is False and item.has_positive_inner_support]
                if actual:
                    start_ns = min(item.start_earliest_ns for item in actual)
                    end_ns = max(item.end_latest_ns for item in actual)
                    eligible.append((central_utc(mapping, start_ns), central_utc(mapping, end_ns)))
                else:
                    unavailable[source.log_artifact_id] = "verified receiver source has no positive non-omitted interval"
            elif source.tool == "sockperf" and unit.kind == "probe_chunk":
                actual = [item for item in windows if item.has_positive_inner_support]
                if actual:
                    eligible.append((central_utc(mapping, min(item.start_earliest_ns for item in actual)),
                                     central_utc(mapping, max(item.end_latest_ns for item in actual))))
                else:
                    unavailable[source.log_artifact_id] = "verified probe chunk has no positive native support"
            elif (source.tool == "sockperf" and unit.kind == "phase"
                    and str(getattr(unit.phase, "value", unit.phase)) == "idle_latency"):
                if len(windows) != 1:
                    unavailable[source.log_artifact_id] = "idle Sockperf source must have one verified probe window"
                    continue
                try:
                    row = sockperf_record(source, windows[0])
                    enabled = max(int(row["sender_enabled_ns"]), int(row["receiver_enabled_ns"]))
                    filter_start = int(row["native_filter_start_ns"])
                    filter_end = int(row["native_filter_end_ns"])
                    termination = int(row["termination_ns"])
                    error_ms = mapping.estimated_error_ms.value
                    if (isinstance(error_ms, bool) or not isinstance(error_ms, (int, float))
                            or not math.isfinite(error_ms) or error_ms < 0):
                        unavailable[source.log_artifact_id] = "idle native window requires a finite nonnegative source clock bound"
                        continue
                    # Bound the fixed nominal window inside both the native
                    # filter and its mapped UTC interval. The source clock
                    # error is applied at both edges, so neither projected
                    # endpoint relies on an uncertain portion of the filter.
                    guard_ns = math.ceil(error_ms * 1_000_000)
                    start_ns = max(enabled + 5_000_000_000, filter_start + guard_ns)
                    requested_end_ns = start_ns + int(unit.measured_seconds) * 1_000_000_000
                    safe_end_ns = min(termination, filter_end - guard_ns)
                    if requested_end_ns > safe_end_ns:
                        unavailable[source.log_artifact_id] = "idle native filter and clock bound cannot contain the full nominal measured window"
                        continue
                    end_ns = requested_end_ns
                    eligible.append((central_utc(mapping, start_ns), central_utc(mapping, end_ns)))
                except (OSError, ValueError, KeyError, TypeError, OverflowError) as exc:
                    unavailable[source.log_artifact_id] = f"idle warm-up source replay failed: {exc}"
        if len(eligible) == 1:
            projected_bounds[unit_id] = eligible[0]
        elif len(eligible) > 1:
            unavailable[unit_id] = "multiple verified source envelopes conflict for one measurement unit"

    timings: list[MeasurementTiming] = []
    for timing in value.timings:
        local_sources: list[AcquisitionSource] = []
        local_mappings: list[Any] = []
        for source, unit_id, mapping, _windows in selected:
            if unit_id != timing.unit_id:
                continue
            try:
                index = local_mappings.index(mapping)
            except ValueError:
                local_mappings.append(mapping)
                index = len(local_mappings) - 1
            local_sources.append(AcquisitionSource.model_validate({
                **source.model_dump(mode="python"), "mapping_indexes": [index]}))
        payload = timing.model_dump(mode="python")
        if local_sources:
            payload["clock_mappings"] = [item.model_dump(mode="python") for item in local_mappings]
            payload["acquisition_sources"] = Evidence[list[AcquisitionSource]](value=local_sources).model_dump(mode="python")
        bounds = projected_bounds.get(timing.unit_id)
        if bounds is not None:
            payload["measured_started_at"] = Evidence[datetime](value=bounds[0]).model_dump(mode="python")
            payload["measured_finished_at"] = Evidence[datetime](value=bounds[1]).model_dump(mode="python")
        timings.append(MeasurementTiming.model_validate(payload))
    merged_records: dict[tuple[str, str, str | None], ArtifactRecord] = {
        (record.artifact_id, record.path, record.unit_id): record for record in value.artifact_records}
    for key, record in by_key.items():
        existing = merged_records.get(key)
        if existing is not None and existing != record:
            raise ValueError("retrieved artifact conflicts with an existing ValidatorInput record")
        merged_records[key] = record
    validated = ValidatorInput.model_validate({**value.model_dump(mode="python"),
        "artifact_records": [item.model_dump(mode="python") for item in merged_records.values()],
        "timings": [item.model_dump(mode="python") for item in timings],
        "cal_quality_policy_source": (dict(cal_quality_policy_source)
            if cal_quality_policy_source is not None else value.cal_quality_policy_source)})
    return validated, sources, unavailable


def _write_exclusive(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(payload); stream.flush(); os.fsync(stream.fileno())


def seal_bundle(root: Path, *, index_name: str = "checksums.sha256") -> tuple[str, dict[str, str]]:
    """Write the final public checksum index last, excluding itself/private files."""
    root = root.resolve(strict=True)
    index = resolve_artifact_path(root, index_name)
    if index.exists() or index.is_symlink():
        raise FileExistsError("checksum index is immutable and must be absent before sealing")
    hashes: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            raise ValueError("bundle sealing refuses symlinks")
        if not path.is_file() or path == index or "private" in path.relative_to(root).parts:
            continue
        rel = path.relative_to(root).as_posix()
        hashes[rel] = _sha256(path)[1]
    payload = "".join(f"{digest}  {name}\n" for name, digest in sorted(hashes.items())).encode("utf-8")
    index.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(index, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o444)
    with os.fdopen(fd, "wb") as stream:
        stream.write(payload); stream.flush(); os.fsync(stream.fileno())
    return hashlib.sha256(payload).hexdigest(), hashes
