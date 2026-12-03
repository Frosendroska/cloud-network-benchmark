"""Capsule and truthful restore/finalize path for closed native archives.

The capsule stores only lifecycle/provenance context. Native bytes stay in the
closed archive and are revalidated after a generation-bound restore. A capsule
cannot set validation state; the production projection and F08 validator do.
"""
from __future__ import annotations

from dataclasses import asdict, is_dataclass
from datetime import datetime, timezone
import base64
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
from types import SimpleNamespace
from typing import Any, Mapping


def _jsonable(value: Any) -> Any:
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    if is_dataclass(value):
        return _jsonable(asdict(value))
    if isinstance(value, bytes):
        return {"$bytes_base64": base64.b64encode(value).decode("ascii")}
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Mapping):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, SimpleNamespace):
        return {str(key): _jsonable(item) for key, item in vars(value).items()}
    if isinstance(value, (tuple, list)):
        return [_jsonable(item) for item in value]
    return value


def _replay_provider_result(result: Any) -> dict[str, Any]:
    """Keep only F08 replay inputs; exclude SSH requests, keys and setup secrets."""
    from .retrieval import RetrievalResult
    values = {}
    for name, outcome in result.values.items():
        evidence = getattr(outcome, "evidence", None)
        if evidence is None:
            if name == "protect":
                evidence = SimpleNamespace(expiry=outcome)
            elif name in {"create", "prepare", "measure"}:
                evidence = outcome
        saved = None
        if name == "measure" and evidence is not None:
            saved = {"outcome": _jsonable(getattr(evidence, "outcome", None)),
                "receiver_command_evidence": _jsonable(getattr(evidence, "receiver_command_evidence", ())),
                "outcome_source_bytes": _jsonable(getattr(evidence, "outcome_source_bytes", None))}
        elif name == "retrieve" and isinstance(evidence, RetrievalResult):
            saved = evidence.model_copy(update={"actions": [], "attempts": [], "records": []}).model_dump(mode="json")
            saved["archive_status"].pop("actions", None)
        elif name == "protect":
            expiry = getattr(evidence, "expiry", getattr(evidence, "expires_at", None))
            saved = {"expiry": _jsonable(expiry)} if expiry is not None else {}
        elif name == "create":
            deployment = evidence if hasattr(evidence, "provider_metadata") else getattr(evidence, "deployment", None)
            saved = {"provider_metadata": _jsonable(getattr(deployment, "provider_metadata", None))}
        elif name == "prepare":
            bootstrap = evidence.get("bootstrap") if isinstance(evidence, Mapping) else None
            saved = {"bootstrap": {"builds": _jsonable(getattr(bootstrap, "builds", ()))}}
        values[name] = {"stage": getattr(outcome, "stage", name),
            "succeeded": bool(getattr(outcome, "succeeded", True)), "evidence": saved}
    return {"provider": result.provider, "execution_state": result.execution_state,
        "cleanup_state": result.cleanup_state, "values": values,
        "stage_times": _jsonable(result.stage_times), "primary_failure": result.primary_failure,
        "secondary_failures": [], "interrupted": bool(result.interrupted),
        "creation_may_have_started": bool(result.creation_may_have_started)}


def _safe_relative(value: str, label: str) -> Path:
    path = PurePosixPath(value)
    if not value or path.is_absolute() or ".." in path.parts or path.as_posix() != value:
        raise ValueError(f"{label} must be a normalized repository-relative path")
    return Path(*path.parts)


def _inventory(root: Path) -> list[dict[str, Any]]:
    if root.is_symlink() or not root.is_dir():
        raise ValueError("native result root must be a real directory")
    rows = []
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            raise ValueError("native result tree cannot contain symlinks")
        if path.is_file():
            data = path.read_bytes()
            rows.append({"path": path.relative_to(root).as_posix(), "size_bytes": len(data),
                "sha256": hashlib.sha256(data).hexdigest()})
    if not rows:
        raise ValueError("native result tree is empty")
    return rows


def _tree_inventory_for_prune(root: Path) -> list[dict[str, Any]]:
    """Inventory a generated scratch tree without following links."""
    if root.is_symlink() or not root.is_dir():
        raise ValueError("replay scratch target is not a real directory")
    rows = []
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            raise ValueError("replay scratch tree contains a symlink")
        if path.is_file():
            if path.stat().st_nlink != 1:
                raise ValueError("replay scratch tree contains a hard link outside its owned file")
            rows.append({"path": path.relative_to(root).as_posix(),
                "size_bytes": path.stat().st_size, "sha256": _digest_file(path)})
        elif not path.is_dir():
            raise ValueError("replay scratch tree contains a non-regular entry")
    return rows


def _digest_file(path: Path) -> str:
    value = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            value.update(block)
    return value.hexdigest()


def _remove_verified_scratch(root: Path, expected: list[dict[str, Any]]) -> int:
    """Remove one exact generated tree after its full inventory is rechecked."""
    root = Path(root)
    if root.is_symlink() or not root.is_dir() or root.resolve(strict=True) != root.absolute():
        raise ValueError("replay scratch target changed or has symlink components")
    if _tree_inventory_for_prune(root) != sorted(expected, key=lambda row: row["path"]):
        raise ValueError("replay scratch inventory changed; refusing deletion")
    # Revalidate the complete tree before the first unlink. Only regular files
    # from this exact generated target are removed; directory cleanup is rmdir-only.
    files = [root / row["path"] for row in sorted(expected, key=lambda row: row["path"])]
    dirs = []
    for current, names, filenames in os.walk(root, topdown=False, followlinks=False):
        current_path = Path(current)
        for name in names:
            candidate = current_path / name
            if candidate.is_symlink() or not candidate.is_dir():
                raise ValueError("replay scratch tree changed during deletion preflight")
            dirs.append(candidate)
        for name in filenames:
            candidate = current_path / name
            if candidate.is_symlink() or not candidate.is_file():
                raise ValueError("replay scratch tree changed during deletion preflight")
    if set(files) != {path for path in root.rglob("*") if path.is_file()}:
        raise ValueError("replay scratch tree contains an undeclared file")
    removed = sum(row["size_bytes"] for row in expected)
    for path in files:
        path.unlink()
    for path in dirs:
        path.rmdir()
    root.rmdir()
    return removed


def _preflight_scratch(root: Path, expected: list[dict[str, Any]]) -> None:
    root = Path(root)
    if root.is_symlink() or not root.is_dir() or root.resolve(strict=True) != root.absolute():
        raise ValueError("replay scratch target changed or has symlink components")
    if _tree_inventory_for_prune(root) != sorted(expected, key=lambda row: row["path"]):
        raise ValueError("replay scratch inventory changed; refusing deletion")


def _archive_scratch_inventory(manifest: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Rebuild the exact downloaded role-archive file inventory from its receipt."""
    rows: list[dict[str, Any]] = []
    manifest_bytes = (json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n").encode()
    rows.append({"path": "manifest.json", "size_bytes": len(manifest_bytes),
        "sha256": hashlib.sha256(manifest_bytes).hexdigest()})
    for role in manifest.get("roles", []):
        name = role.get("role")
        if name not in {"vm_a", "vm_b"}:
            raise ValueError("archive role is not valid for bounded scratch cleanup")
        files, parts = role.get("files"), role.get("parts")
        if not isinstance(files, list) or not isinstance(parts, list):
            raise ValueError("archive role inventory is incomplete")
        role_manifest = {"schema_version": 1, "format": "deterministic-tar-gzip",
            "raw_bytes": sum(row["size_bytes"] for row in files),
            "archive_bytes": role.get("archive_bytes"), "archive_sha256": role.get("archive_sha256"),
            "files": files, "parts": parts}
        data = (json.dumps(role_manifest, sort_keys=True, separators=(",", ":")) + "\n").encode()
        rows.append({"path": f"{name}/manifest.json", "size_bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest()})
        for part in parts:
            rows.append({"path": f"{name}/{part['path']}", "size_bytes": part["size_bytes"],
                "sha256": part["sha256"]})
    return sorted(rows, key=lambda row: row["path"])


def _check_fresh_replay_quota(*, free_bytes: int, evidence_path: Path,
        evidence_sha256: str, metadata_headroom_bytes: int,
        projected_other_growth_bytes: int, reserve_bytes: int, now: datetime) -> None:
    from .storage_admission import validate_controller_quota_evidence
    validate_controller_quota_evidence(free_bytes, evidence_path, evidence_sha256)
    evidence = json.loads(Path(evidence_path).read_text(encoding="utf-8"))
    measured_at = evidence.get("measured_at")
    if not isinstance(measured_at, str):
        raise ValueError("opt-in replay pruning requires fresh measured_at quota evidence")
    try:
        timestamp = datetime.fromisoformat(measured_at.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("replay quota evidence measured_at is invalid") from exc
    if timestamp.tzinfo is None:
        raise ValueError("replay quota evidence measured_at must include a UTC offset")
    age = (now.astimezone(timezone.utc) - timestamp.astimezone(timezone.utc)).total_seconds()
    if age < -60 or age > 900:
        raise ValueError("replay quota evidence must be no more than 15 minutes old")
    for field, expected in (("metadata_headroom_bytes", metadata_headroom_bytes),
            ("projected_other_growth_bytes", projected_other_growth_bytes),
            ("reserve_bytes", reserve_bytes)):
        if type(evidence.get(field)) is not int or evidence[field] != expected:
            raise ValueError(f"replay quota evidence does not bind the planned {field}")


def check_batch_replay_storage_admission(*, capsule_path: Path,
        expected_capsule_sha256: str, additional_raw_copies_at_peak: int,
        prior_replay_payload_bytes: int, controller_quota_free_bytes: int,
        controller_quota_evidence_path: Path, controller_quota_evidence_sha256: str,
        metadata_headroom_bytes: int, projected_other_growth_bytes: int,
        minimum_free_bytes: int, evaluated_at: datetime | None = None) -> dict[str, Any]:
    """Pure preflight for WEEK replay; creates no roots and opens no backend."""
    capsule_path = Path(capsule_path)
    if capsule_path.is_symlink() or not capsule_path.is_file():
        raise ValueError("replay capsule must be a regular non-symlink file")
    encoded = capsule_path.read_bytes()
    if hashlib.sha256(encoded).hexdigest() != expected_capsule_sha256:
        raise ValueError("replay capsule bytes differ from their separately bound digest")
    capsule = json.loads(encoded)
    if capsule.get("schema_version") != 2 or capsule.get("status") != "archive_pending_replay":
        raise ValueError("capsule is not a batch archive-pending replay capsule")
    archives = capsule.get("archives")
    if not isinstance(archives, dict) or not archives:
        raise ValueError("capsule has no provider archive receipts")
    if (type(additional_raw_copies_at_peak) is not int or additional_raw_copies_at_peak < 0
            or type(prior_replay_payload_bytes) is not int or prior_replay_payload_bytes < 0
            or type(controller_quota_free_bytes) is not int or controller_quota_free_bytes < 0
            or type(metadata_headroom_bytes) is not int or metadata_headroom_bytes <= 0
            or type(projected_other_growth_bytes) is not int or projected_other_growth_bytes <= 0
            or type(minimum_free_bytes) is not int or minimum_free_bytes <= 0):
        raise ValueError("replay storage admission bounds must be positive integers")
    raw_bytes = compressed_bytes = 0
    for receipt in archives.values():
        if not isinstance(receipt, dict):
            raise ValueError("replay archive receipt must be an object")
        manifest = receipt.get("manifest")
        if not isinstance(manifest, dict):
            raise ValueError("replay archive receipt lacks its immutable manifest")
        from .retrieval import RetrievalManifest
        closed = RetrievalManifest.model_validate(manifest.get("closed_inventory"))
        raw_bytes += sum(item.expected_size_bytes for item in closed.items)
        roles = manifest.get("roles")
        if not isinstance(roles, list) or {row.get("role") for row in roles if isinstance(row, dict)} != {"vm_a", "vm_b"}:
            raise ValueError("replay archive does not contain both complete role inventories")
        archive_values = [row.get("archive_bytes") for row in roles if isinstance(row, dict)]
        if len(archive_values) != 2 or any(type(value) is not int or value <= 0 for value in archive_values):
            raise ValueError("replay archive role sizes are invalid")
        compressed_bytes += sum(archive_values)
    raw_copy_count = 3 + additional_raw_copies_at_peak
    payload_bytes = compressed_bytes + raw_copy_count * raw_bytes
    peak = (prior_replay_payload_bytes + payload_bytes
        + metadata_headroom_bytes + projected_other_growth_bytes)
    required = peak + minimum_free_bytes
    _check_fresh_replay_quota(free_bytes=controller_quota_free_bytes,
        evidence_path=Path(controller_quota_evidence_path),
        evidence_sha256=controller_quota_evidence_sha256,
        metadata_headroom_bytes=metadata_headroom_bytes,
        projected_other_growth_bytes=projected_other_growth_bytes,
        reserve_bytes=minimum_free_bytes, now=evaluated_at or datetime.now(timezone.utc))
    if controller_quota_free_bytes < required:
        raise OSError(f"user quota cannot cover bounded replay peak: need {required} bytes, have {controller_quota_free_bytes}")
    return {"raw_bytes": raw_bytes, "compressed_archive_bytes": compressed_bytes,
        "raw_copy_count_at_peak": raw_copy_count,
        "metadata_headroom_bytes": metadata_headroom_bytes,
        "projected_other_growth_bytes": projected_other_growth_bytes,
        "prior_replay_payload_bytes": prior_replay_payload_bytes,
        "payload_bytes": payload_bytes, "reserve_bytes": minimum_free_bytes,
        "required_free_bytes": required,
        "observed_user_quota_free_bytes": controller_quota_free_bytes}

def write_batch_replay_capsule(path: Path, *, archives: Mapping[str, Mapping[str, Any]],
        parent_manifest_path: Path, child_manifest_paths: Mapping[str, Path],
        result_roots: Mapping[str, Path], provider_results: Mapping[str, Any],
        reservation: Any, repository_root: Path, maximum_capsule_bytes: int,
        results_root: Path | None = None, allow_partial_week: bool = False) -> dict[str, Any]:
    """Persist bounded immutable provenance for a fully verified provider batch."""
    from .retrieval import RetrievalManifest
    if type(allow_partial_week) is not bool:
        raise ValueError("allow_partial_week must be an explicit boolean")
    if (not archives or set(archives) != set(child_manifest_paths) or set(archives) != set(result_roots)
            or (set(archives) != set(provider_results) and not allow_partial_week)
            or not set(archives).issubset(provider_results)):
        raise ValueError("capsule archive, manifest, result and provider sets must match exactly unless bounded WEEK partial mode is enabled")
    if allow_partial_week:
        for provider in set(provider_results) - set(archives):
            state = getattr(provider_results[provider], "execution_state", None)
            failure = getattr(provider_results[provider], "primary_failure", None)
            if not failure and state not in {"failed", "cleanup_failed", "interrupted"}:
                raise ValueError("unarchived WEEK provider must retain an observed failure state")
    if type(maximum_capsule_bytes) is not int or maximum_capsule_bytes <= 0:
        raise ValueError("capsule state requires a positive measured maximum byte bound")
    root = Path(repository_root).resolve(strict=True)
    approved_results_root = None
    if results_root is not None:
        candidate = Path(results_root)
        if candidate.is_symlink() or not candidate.is_dir() or candidate.resolve(strict=True) != candidate.absolute():
            raise ValueError("approved results root must be an existing real directory")
        approved_results_root = candidate.resolve(strict=True)
        if approved_results_root == root or root in approved_results_root.parents:
            raise ValueError("approved results root must be an explicit external source root")
    parent_path = Path(parent_manifest_path).resolve(strict=True)
    def source_path(source: Path, label: str) -> str:
        if source.is_symlink() or source.resolve(strict=True) != source.absolute():
            raise ValueError(f"{label} cannot have symlink components")
        resolved = source.resolve(strict=True)
        try:
            return resolved.relative_to(root).as_posix()
        except ValueError:
            if approved_results_root is None or (resolved != approved_results_root and approved_results_root not in resolved.parents):
                raise ValueError(f"{label} must remain inside the owning repository or approved results root")
            return "@approved-results/" + resolved.relative_to(approved_results_root).as_posix()
    parent_relative = source_path(parent_path, "parent manifest")
    parent_manifest = json.loads(parent_path.read_text(encoding="utf-8"))
    normalized_archives, child_manifests, path_rows, context_rows = {}, {}, {}, {}
    for provider in sorted(archives):
        receipt = _jsonable(dict(archives[provider]))
        if receipt.get("status") != "verified" or receipt.get("verified") is not True:
            raise ValueError(f"{provider} has no completely verified archive")
        if not receipt.get("completion_generation") or not receipt.get("manifest_sha256"):
            raise ValueError("archive receipt lacks its immutable manifest/completion generation")
        manifest = receipt.get("manifest")
        if not isinstance(manifest, dict):
            raise ValueError("verified archive receipt is missing its immutable manifest")
        manifest_bytes = (json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n").encode()
        if hashlib.sha256(manifest_bytes).hexdigest() != receipt["manifest_sha256"]:
            raise ValueError("archive manifest bytes do not match their generation-bound digest")
        if manifest.get("provider") != provider or manifest.get("run_id") != receipt.get("run_id"):
            raise ValueError("archive manifest provider/run identity differs from its receipt")
        closed = RetrievalManifest.model_validate(manifest.get("closed_inventory"))
        expected = {role: [] for role in ("vm_a", "vm_b")}
        for item in closed.items:
            relative = str(PurePosixPath(item.source_path).relative_to(PurePosixPath(closed.remote_workspace)))
            expected[item.source_role].append({"path": relative, "size_bytes": item.expected_size_bytes,
                "sha256": item.expected_sha256})
        for row in manifest.get("roles", []):
            if row.get("files") != sorted(expected[row.get("role")], key=lambda item: item["path"]):
                raise ValueError("archive role inventory differs from the frozen closed retrieval manifest")
        normalized_archives[provider] = receipt
        child_source = Path(child_manifest_paths[provider])
        result_source = Path(result_roots[provider])
        path_rows[f"{provider}:child"] = source_path(child_source, f"{provider} child")
        path_rows[f"{provider}:result"] = source_path(result_source, f"{provider} result")
        child_path = child_source.resolve(strict=True)
        result_root = result_source.resolve(strict=True)
        child_manifests[provider] = json.loads(child_path.read_text(encoding="utf-8"))
        context_rows[provider] = _inventory(result_root)
        # No remote artifact bytes may already have been staged on the controller.
        if set(row["path"] for row in context_rows[provider]) & {
                item.destination_path for item in closed.items}:
            raise ValueError("native guest artifact bytes are already present in the controller result tree")
    document = {"schema_version": 2, "status": "archive_pending_replay",
        "parent_path": parent_relative, "parent_manifest": parent_manifest,
        "approved_results_root": (str(approved_results_root) if approved_results_root else None),
        "week_partial": bool(allow_partial_week and set(archives) != set(provider_results)),
        "child_paths": {provider: path_rows[f"{provider}:child"] for provider in sorted(archives)},
        "result_paths": {provider: path_rows[f"{provider}:result"] for provider in sorted(archives)},
        "child_manifests": child_manifests, "controller_context_inventory": context_rows,
        "archives": normalized_archives,
        "provider_results": {provider: _replay_provider_result(provider_results[provider])
            for provider in sorted(provider_results)},
        "reservation": _jsonable(reservation)}
    encoded = (json.dumps(document, sort_keys=True, separators=(",", ":")) + "\n").encode()
    if len(encoded) > maximum_capsule_bytes:
        raise ValueError("immutable replay capsule exceeds its measured controller-state bound")
    destination = Path(path)
    if destination.exists() or destination.is_symlink():
        raise FileExistsError("replay capsule path must be new and exclusive")
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.parent.is_symlink():
        raise ValueError("replay capsule directory cannot be a symlink")
    fd = os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(encoded); stream.flush(); os.fsync(stream.fileno())
    return {"status": document["status"], "path": str(destination),
        "sha256": hashlib.sha256(encoded).hexdigest(), "bytes": len(encoded),
        "providers": sorted(archives), "week_partial": document["week_partial"], "manifest_sha256": {
            provider: normalized_archives[provider]["manifest_sha256"] for provider in sorted(archives)}}


def write_replay_capsule(path: Path, *, archive_receipt: Mapping[str, Any],
        archive_manifest_path: Path,
        parent_manifest_path: Path, child_manifest_path: Path, child_result_root: Path,
        repository_root: Path, provider_result: Any, reservation: Any) -> dict[str, Any]:
    """Persist immutable source-bound lifecycle context next to a verified archive."""
    if archive_receipt.get("status") != "verified" or archive_receipt.get("verified") is not True:
        raise ValueError("only a closed, remotely verified archive can receive a replay capsule")
    objects = archive_receipt.get("objects")
    if (not isinstance(objects, list) or not objects
            or any(not isinstance(row, dict) or not row.get("key")
                   or not row.get("generation") or type(row.get("size_bytes")) is not int
                   or row["size_bytes"] < 0 for row in objects)
            or not archive_receipt.get("completion_generation")):
        raise ValueError("archive receipt must bind every object and completion generation")
    root = Path(repository_root).resolve(strict=True)
    paths = {}
    for label, source in (("parent", parent_manifest_path), ("child", child_manifest_path),
                          ("result", child_result_root)):
        source = Path(source).resolve(strict=True)
        try:
            relative = source.relative_to(root).as_posix()
        except ValueError as exc:
            raise ValueError(f"{label} source must remain inside the owning repository") from exc
        paths[label] = relative
    archive_manifest_path = Path(archive_manifest_path)
    if archive_manifest_path.is_symlink() or not archive_manifest_path.is_file():
        raise ValueError("closed archive manifest must be a regular file")
    manifest_bytes = archive_manifest_path.read_bytes()
    if hashlib.sha256(manifest_bytes).hexdigest() != archive_receipt.get("manifest_sha256"):
        raise ValueError("archive manifest bytes differ from the verified receipt digest")
    archive_manifest = json.loads(manifest_bytes)
    inventory = _inventory(Path(child_result_root))
    if archive_manifest.get("files") != inventory:
        raise ValueError("closed archive manifest inventory differs from the lifecycle result tree")
    parent = json.loads(Path(parent_manifest_path).read_text(encoding="utf-8"))
    child = json.loads(Path(child_manifest_path).read_text(encoding="utf-8"))
    if child.get("run_id") != archive_receipt.get("run_id", child.get("run_id")):
        raise ValueError("child run identity differs from the verified archive")
    payload = {"schema_version": 1, "status": "archive_pending_replay",
        "archive": _jsonable(dict(archive_receipt)),
        "closed_inventory": inventory,
        "paths": paths, "parent_manifest": parent, "child_manifest": child,
        "provider_result": _jsonable(provider_result),
        "reservation": _jsonable(reservation)}
    encoded = (json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n").encode()
    destination = Path(path)
    if destination.exists() or destination.is_symlink():
        raise FileExistsError("replay capsule path must be new and exclusive")
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(encoded); stream.flush(); os.fsync(stream.fileno())
    return {"status": payload["status"], "path": str(destination),
        "sha256": hashlib.sha256(encoded).hexdigest(), "bytes": len(encoded),
        "run_id": child["run_id"], "manifest_sha256": archive_receipt.get("manifest_sha256")}


def _decode_bytes(value: Any) -> Any:
    if isinstance(value, dict) and set(value) == {"$bytes_base64"}:
        return base64.b64decode(value["$bytes_base64"], validate=True)
    if isinstance(value, dict):
        return {key: _decode_bytes(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_decode_bytes(item) for item in value]
    return value


def _restore_lifecycle(provider: str, document: Mapping[str, Any], reservation: Any) -> Any:
    from .contracts.admission import ExpiryEvidence
    from .contracts.artifacts import ArtifactRecord
    from .contracts.validation import ValidationResult
    from .lifecycle_adapters import RemoteGuestExecution
    from .lifecycle_guest import GuestOutcome
    from .orchestration import LifecycleResult, ProviderLifecycleResult, ProviderStageOutcome
    from .retrieval import RetrievalResult

    values = {}
    for name, row in document.get("values", {}).items():
        evidence = _decode_bytes(row.get("evidence"))
        if name == "measure" and isinstance(evidence, dict):
            outcome = GuestOutcome.model_validate(evidence["outcome"]) if evidence.get("outcome") else None
            from .contracts.measurements import CommandEvidence
            evidence = RemoteGuestExecution(outcome=outcome,
                actions=tuple(evidence.get("actions", ())), failure=evidence.get("failure"),
                receiver_command_evidence=tuple(CommandEvidence.model_validate(item)
                    for item in evidence.get("receiver_command_evidence", ())),
                outcome_source_bytes=evidence.get("outcome_source_bytes"))
        elif name == "retrieve" and isinstance(evidence, dict):
            evidence = RetrievalResult.model_validate(evidence)
        elif name == "prepare" and isinstance(evidence, dict):
            bootstrap = evidence.get("bootstrap")
            if isinstance(bootstrap, dict):
                from .bootstrap import BuildObservation
                evidence["bootstrap"] = SimpleNamespace(builds=[BuildObservation.model_validate(item)
                    for item in bootstrap.get("builds", ())])
        elif name == "create" and isinstance(evidence, dict):
            if evidence.get("provider_metadata") is not None:
                from .contracts.common import StructuredEvidence
                evidence = SimpleNamespace(provider_metadata=StructuredEvidence.model_validate(
                    evidence["provider_metadata"]))
            else:
                evidence = SimpleNamespace()
        elif name == "protect" and isinstance(evidence, dict) and isinstance(evidence.get("expiry"), dict):
            evidence = SimpleNamespace(expiry=ExpiryEvidence.model_validate(evidence["expiry"]))
        values[name] = ProviderStageOutcome(stage=row["stage"], succeeded=row["succeeded"], evidence=evidence)
    stage_times = {}
    for stage, pair in document.get("stage_times", {}).items():
        stage_times[stage] = {key: datetime.fromisoformat(value) for key, value in pair.items()}
    provider_result = ProviderLifecycleResult(provider=provider,
        execution_state=document.get("execution_state", "initialized"),
        cleanup_state=document.get("cleanup_state", "not_started"), values=values,
        primary_failure=document.get("primary_failure"),
        secondary_failures=list(document.get("secondary_failures", ())),
        interrupted=bool(document.get("interrupted", False)),
        creation_may_have_started=bool(document.get("creation_may_have_started", False)),
        stage_times=stage_times)
    return LifecycleResult(provider_results={provider: provider_result}, completed=True,
        reservation_evidence=reservation)


def finalize_restored_capsule(*, capsule_path: Path, native_root: Path,
        repository_root: Path, evaluated_at: datetime | None = None) -> dict[str, Any]:
    """Restore lifecycle context and use the production projection/F08/analysis path."""
    from .contracts.admission import ReservationEvidence
    from .manifests import CampaignManifest, ChildRunManifest

    capsule_path, native_root = Path(capsule_path), Path(native_root)
    if capsule_path.is_symlink() or not capsule_path.is_file():
        raise ValueError("replay capsule must be a regular non-symlink file")
    capsule_bytes = capsule_path.read_bytes()
    capsule = json.loads(capsule_bytes)
    if capsule.get("schema_version") != 1 or capsule.get("status") != "archive_pending_replay":
        raise ValueError("capsule is not an archive-pending replay capsule")
    archive = capsule.get("archive", {})
    if (archive.get("status") != "verified" or archive.get("verified") is not True
            or not archive.get("completion_generation") or not archive.get("manifest_sha256")):
        raise ValueError("capsule is not bound to a verified generation-bound closed archive")
    expected_inventory = capsule.get("closed_inventory")
    if not isinstance(expected_inventory, list) or _inventory(native_root) != expected_inventory:
        raise ValueError("restored native inventory differs from the immutable capsule inventory")
    repository_root = Path(repository_root).resolve(strict=True)
    paths = capsule.get("paths", {})
    manifest_targets = {key: repository_root / _safe_relative(paths[key], f"{key} manifest path")
        for key in ("parent", "child")}
    result_target = repository_root / _safe_relative(paths["result"], "result path")
    if any(path.exists() or path.is_symlink() for path in (*manifest_targets.values(), result_target)):
        raise FileExistsError("restore targets must all be new; no existing result or manifest will be overwritten")
    if any(parent.is_symlink() for path in (*manifest_targets.values(), result_target)
           for parent in (path, *path.parents) if parent != repository_root.parent):
        raise ValueError("restore targets cannot traverse symlink components")
    child = ChildRunManifest.model_validate(capsule["child_manifest"])
    parent = CampaignManifest.model_validate(capsule["parent_manifest"])
    provider = str(child.provider)
    if child.run_id != archive.get("run_id", child.run_id):
        raise ValueError("capsule run identity differs from the archive identity")
    if result_target.as_posix() != str(Path(paths["result"])):
        raise ValueError("result path is not normalized")
    result_target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(native_root, result_target, symlinks=False)
    for label, target in manifest_targets.items():
        target.parent.mkdir(parents=True, exist_ok=True)
        doc = capsule[f"{label}_manifest"]
        fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write((json.dumps(doc, sort_keys=True, indent=2) + "\n").encode())
            stream.flush(); os.fsync(stream.fileno())
    reservation = ReservationEvidence.model_validate(capsule["reservation"])
    lifecycle = _restore_lifecycle(provider, capsule["provider_result"], reservation)
    from .lifecycle_projection import finalize_production_batch
    children = {provider: child}
    values = finalize_production_batch(parent_path=manifest_targets["parent"], children=children,
        parent=parent, lifecycle=lifecycle, repository_root=repository_root,
        evaluated_at=evaluated_at)
    validation, summary = values[provider]
    if validation.run_id != child.run_id:
        raise ValueError("production validator returned another run identity")
    result = {"status": "replayed", "run_id": child.run_id,
        "validation_status": validation.validation_status.model_dump(mode="json"),
        "validation_result": validation.model_dump(mode="json"), "summary": summary,
        "result_root": str(result_target), "capsule_sha256": hashlib.sha256(capsule_bytes).hexdigest(),
        "archive_manifest_sha256": archive["manifest_sha256"]}
    if validation.validation_status.data_validity != "valid":
        result["status"] = "replayed_invalid"
    # Reuse the existing relocatable export descriptor and deterministic native
    # analysis reader. Invalid inputs remain in the report with their actual state.
    from .campaign_export import export_entry
    export_path = repository_root / "results" / "analysis" / "archive-replays" / child.run_id
    stage = {"results_root": str(repository_root / "results"),
        "repository_root": str(repository_root), "stage_id": "archive-replay",
        "entries": []}
    entry = {"entry_id": child.run_id, "run_ids": {provider: child.run_id},
        "parent_manifest_path": str(manifest_targets["parent"])}
    selection = export_entry(stage, entry, export_path)
    if selection is None:
        raise ValueError("validated restored run did not produce a relocatable analysis descriptor")
    from .analysis import analyze_selection
    report = analyze_selection(selection, analysis_git=child.implementation_git)
    report_path = export_path / "analysis-report.json"
    fd = os.open(report_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write((json.dumps(report.payload, sort_keys=True, indent=2) + "\n").encode())
        stream.flush(); os.fsync(stream.fileno())
    result["analysis"] = {"status": "completed", "selection_path": str(selection),
        "selection_sha256": hashlib.sha256(selection.read_bytes()).hexdigest(),
        "report_path": str(report_path), "report_sha256": hashlib.sha256(report_path.read_bytes()).hexdigest()}
    return result


def restore_and_finalize_batch_capsule(*, capsule_path: Path, expected_capsule_sha256: str,
        backend: Any | None, bucket: str, archive_staging_root: Path, materialization_root: Path,
        repository_root: Path, maximum_part_bytes: int, minimum_free_bytes: int = 0,
        admit_replay_storage: bool = False,
        prepare_replay_roots: bool = False,
        additional_raw_copies_at_peak: int = 0,
        prior_replay_payload_bytes: int = 0,
        evaluated_at: datetime | None = None, prune_verified_scratch: bool = False,
        backend_factory: Any | None = None, closed_export_entry_id: str | None = None,
        closed_export_results_root: Path | None = None,
        approved_results_root: Path | None = None,
        controller_quota_free_bytes: int | None = None,
        controller_quota_evidence_path: Path | None = None,
        controller_quota_evidence_sha256: str | None = None,
        metadata_headroom_bytes: int | None = None,
        projected_other_growth_bytes: int | None = None) -> dict[str, Any]:
    """Restore every provider archive, attach verified records, run F08, then F12.

    Scratch pruning is opt-in and requires fresh, hash-bound quota evidence plus
    source-bound growth, metadata and reserve bounds. The default retains all
    downloaded and restored scratch trees.
    """
    from .contracts.admission import ReservationEvidence
    from .contracts.artifacts import ArtifactRecord
    from .contracts.common import Evidence, StringEvidence
    from .contracts.validation import ValidationResult
    from .manifests import CampaignManifest, ChildRunManifest
    from .orchestration import LifecycleResult, ProviderStageOutcome
    from .retrieval import RetrievalManifest, RetrievalResult
    from .gcs_archive import materialize_verified_guest_archives

    capsule_path = Path(capsule_path)
    if capsule_path.is_symlink() or not capsule_path.is_file():
        raise ValueError("replay capsule must be a regular non-symlink file")
    capsule_bytes = capsule_path.read_bytes()
    if hashlib.sha256(capsule_bytes).hexdigest() != expected_capsule_sha256:
        raise ValueError("replay capsule bytes differ from their separately bound digest")
    capsule = json.loads(capsule_bytes)
    if capsule.get("schema_version") != 2 or capsule.get("status") != "archive_pending_replay":
        raise ValueError("capsule is not a batch archive-pending replay capsule")
    archives = capsule.get("archives")
    if not isinstance(archives, dict) or not archives:
        raise ValueError("capsule has no provider archive receipts")
    replay_storage_projection = None
    if type(prune_verified_scratch) is not bool:
        raise ValueError("prune_verified_scratch must be an explicit boolean")
    if type(admit_replay_storage) is not bool:
        raise ValueError("admit_replay_storage must be an explicit boolean")
    if type(prepare_replay_roots) is not bool:
        raise ValueError("prepare_replay_roots must be an explicit boolean")
    if type(additional_raw_copies_at_peak) is not int or additional_raw_copies_at_peak < 0:
        raise ValueError("additional_raw_copies_at_peak must be a nonnegative integer")
    if type(prior_replay_payload_bytes) is not int or prior_replay_payload_bytes < 0:
        raise ValueError("prior_replay_payload_bytes must be a nonnegative integer")
    if prune_verified_scratch or admit_replay_storage:
        if (type(controller_quota_free_bytes) is not int or controller_quota_free_bytes < 0
                or controller_quota_evidence_path is None or controller_quota_evidence_sha256 is None
                or type(metadata_headroom_bytes) is not int or metadata_headroom_bytes <= 0
                or type(projected_other_growth_bytes) is not int or projected_other_growth_bytes <= 0
                or type(minimum_free_bytes) is not int or minimum_free_bytes <= 0):
            raise ValueError("replay storage admission requires fresh quota evidence, positive metadata, workspace-growth, and reserve bounds")
        if prune_verified_scratch and (not isinstance(closed_export_entry_id, str)
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", closed_export_entry_id)):
            raise ValueError("opt-in replay pruning requires the registered closed-export entry id")
        if prune_verified_scratch and closed_export_results_root is None:
            raise ValueError("opt-in replay pruning requires the verified stage results root")
        if prune_verified_scratch:
            closed_export_results_root = Path(closed_export_results_root)
            if (closed_export_results_root.is_symlink() or not closed_export_results_root.is_dir()
                    or closed_export_results_root.resolve(strict=True) != closed_export_results_root.absolute()):
                raise ValueError("verified stage results root must be an existing real directory")
        # This is the final replay-storage consumer before creating roots or
        # opening the lazy archive backend. WEEK can admit retention without
        # pruning; the separate prune flag keeps the legacy opt-in behavior.
        replay_storage_projection = check_batch_replay_storage_admission(
            capsule_path=capsule_path, expected_capsule_sha256=expected_capsule_sha256,
            additional_raw_copies_at_peak=additional_raw_copies_at_peak,
            prior_replay_payload_bytes=prior_replay_payload_bytes,
            controller_quota_free_bytes=controller_quota_free_bytes,
            controller_quota_evidence_path=Path(controller_quota_evidence_path),
            controller_quota_evidence_sha256=controller_quota_evidence_sha256,
            metadata_headroom_bytes=metadata_headroom_bytes,
            projected_other_growth_bytes=projected_other_growth_bytes,
            minimum_free_bytes=minimum_free_bytes)
    repository_root = Path(repository_root).resolve(strict=True)
    approved_root_text = capsule.get("approved_results_root")
    approved_root = None
    if approved_root_text is not None:
        # A caller must independently supply the approved source root; the capsule
        # cannot authorize arbitrary absolute filesystem locations by itself.
        if approved_results_root is None:
            raise ValueError("external capsule paths require the caller-supplied approved results root")
        approved_root = Path(approved_results_root)
        if str(approved_root.absolute()) != approved_root_text:
            raise ValueError("caller-supplied results root differs from the capsule source identity")
        if approved_root.is_symlink() or not approved_root.is_dir() or approved_root.resolve(strict=True) != approved_root.absolute():
            raise ValueError("capsule approved results root is unavailable or has symlink components")

    def source_target(value: str, label: str) -> Path:
        if value.startswith("@approved-results/"):
            if approved_root is None:
                raise ValueError("external capsule paths require the caller-bound approved results root")
            relative = _safe_relative(value.removeprefix("@approved-results/"), label)
            target = approved_root / relative
            if any(part.is_symlink() for part in (target, *target.parents) if part != approved_root.parent):
                raise ValueError(f"{label} contains a symlink component")
            return target
        return repository_root / _safe_relative(value, label)
    archive_staging_root, materialization_root = Path(archive_staging_root), Path(materialization_root)
    if prepare_replay_roots:
        # Create per-entry roots only after the retained-payload quota check.
        for path, label in ((archive_staging_root, "archive staging root"),
                            (materialization_root, "materialization root")):
            if path.exists() or path.is_symlink():
                raise FileExistsError(f"{label} must be a new per-capsule directory")
            if any(parent.is_symlink() for parent in (path.parent, *path.parent.parents)):
                raise ValueError(f"{label} has a symlink ancestor")
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            if path.parent.is_symlink() or not path.parent.is_dir():
                raise ValueError(f"{label} parent is not a real directory")
            path.mkdir(mode=0o700)
    for path, label in ((archive_staging_root, "archive staging root"),
                        (materialization_root, "materialization root")):
        if path.is_symlink() or not path.is_dir() or path.resolve(strict=True) != path.absolute():
            raise ValueError(f"{label} must be an existing real directory without symlink components")
    if backend is None:
        if backend_factory is None:
            raise ValueError("archive replay requires a backend or a lazy backend factory")
        backend = backend_factory()
    native_roots = {}
    for provider, receipt in sorted(archives.items()):
        if receipt.get("bucket") != bucket:
            raise ValueError("requested archive bucket differs from the pinned capsule receipt")
        staging = archive_staging_root / provider
        if staging.exists() or staging.is_symlink():
            raise FileExistsError("provider archive restore staging must be new")
        staging.mkdir(mode=0o700)
        restored = materialize_verified_guest_archives(backend=backend, bucket=bucket,
            provider=provider, experiment_id=receipt["manifest"]["experiment_id"],
            run_id=receipt["run_id"], expected_manifest_sha256=receipt["manifest_sha256"],
            archive_directory=staging, materialization_root=materialization_root,
            maximum_part_bytes=maximum_part_bytes, minimum_free_bytes=minimum_free_bytes)
        if restored.get("completion_generation") != receipt.get("completion_generation"):
            raise ValueError("restored completion generation differs from the capsule receipt")
        native_roots[provider] = Path(restored["native_root"])
    if set(native_roots) != set(capsule.get("child_manifests", {})):
        raise ValueError("restored provider set differs from capsule child set")

    parent_path = source_target(capsule["parent_path"], "parent manifest path")
    if parent_path.is_symlink() or not parent_path.is_file():
        raise ValueError("source parent manifest is unavailable")
    parent_doc = json.loads(parent_path.read_text(encoding="utf-8"))
    if parent_doc != capsule["parent_manifest"]:
        raise ValueError("source parent manifest changed after capsule creation")
    parent = CampaignManifest.model_validate(parent_doc)
    children = {}
    child_paths = {}
    result_roots = {}
    for provider in sorted(native_roots):
        child_path = source_target(capsule["child_paths"][provider], "child manifest path")
        result_root = source_target(capsule["result_paths"][provider], "result root path")
        if child_path.is_symlink() or not child_path.is_file() or result_root.is_symlink() or not result_root.is_dir():
            raise ValueError("source child manifest or context result root is unavailable")
        child_doc = json.loads(child_path.read_text(encoding="utf-8"))
        if child_doc != capsule["child_manifests"][provider]:
            raise ValueError("source child manifest changed after capsule creation")
        if _inventory(result_root) != capsule["controller_context_inventory"][provider]:
            raise ValueError("controller context inventory changed after capsule creation")
        child = ChildRunManifest.model_validate(child_doc)
        archive = archives[provider]
        if child.run_id != archive.get("run_id") or str(child.provider) != provider:
            raise ValueError("restored archive identity differs from the source child manifest")
        closed = RetrievalManifest.model_validate(archive["manifest"]["closed_inventory"])
        expected_inventory = sorted(({"path": item.destination_path,
            "size_bytes": item.expected_size_bytes, "sha256": item.expected_sha256} for item in closed.items),
            key=lambda row: row["path"])
        if _inventory(native_roots[provider]) != expected_inventory:
            raise ValueError("restored native tree differs from the immutable role/archive inventory")
        for row in expected_inventory:
            source, target = native_roots[provider] / row["path"], result_root / row["path"]
            if target.is_symlink():
                raise ValueError("native result destination cannot be a symlink")
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists():
                if _inventory(target.parent)[0].get("sha256") != row["sha256"]:
                    raise ValueError("existing native result bytes differ from the immutable archive")
            else:
                with source.open("rb") as incoming, target.open("xb") as outgoing:
                    shutil.copyfileobj(incoming, outgoing, 1024 * 1024)
                    outgoing.flush(); os.fsync(outgoing.fileno())
            observed = _inventory(target.parent)
            matches = [entry for entry in observed if entry["path"] == target.name]
            if len(matches) != 1 or matches[0]["sha256"] != row["sha256"] or matches[0]["size_bytes"] != row["size_bytes"]:
                raise ValueError("native result publication failed its immutable size/hash verification")
        children[provider] = child
        child_paths[provider] = child_path
        result_roots[provider] = result_root

    reservation = ReservationEvidence.model_validate(capsule["reservation"])
    provider_results = {}
    for provider, document in capsule["provider_results"].items():
        if provider not in archives:
            continue
        restored_lifecycle = _restore_lifecycle(provider, document, reservation)
        provider_result = restored_lifecycle.provider_results[provider]
        stage_outcome = provider_result.values.get("retrieve")
        if stage_outcome is None or stage_outcome.succeeded is not True:
            raise ValueError("capsule provider retrieval stage was not successful")
        archive = archives[provider]
        closed = RetrievalManifest.model_validate(archive["manifest"]["closed_inventory"])
        records = []
        for item in closed.items:
            target = result_roots[provider] / item.destination_path
            data_hash = hashlib.sha256()
            size = 0
            with target.open("rb") as stream:
                for block in iter(lambda: stream.read(1024 * 1024), b""):
                    data_hash.update(block); size += len(block)
            if (size, data_hash.hexdigest()) != (item.expected_size_bytes, item.expected_sha256):
                raise ValueError("native artifact failed verification before record creation")
            record = ArtifactRecord(artifact_id=item.artifact_id, path=item.destination_path,
                kind=item.kind, producer=item.source_role, unit_id=item.unit_id,
                deployment_id=item.deployment_id, closed=True,
                size_bytes=Evidence[int](value=size), sha256=StringEvidence(value=data_hash.hexdigest()),
                retrieval_state="verified")
            record.verify_materialized_file(result_roots[provider])
            records.append(record)
        retrieval = RetrievalResult.model_validate(stage_outcome.evidence)
        retrieval = retrieval.model_copy(update={"records": records, "complete": True,
            "archive_status": {**retrieval.archive_status, "status": "materialized_pending_replay",
                "verified": True, "validation_state": "native_restored_pending_validation"}})
        provider_result.values["retrieve"] = ProviderStageOutcome(stage="retrieve",
            succeeded=True, evidence=retrieval)
        provider_results[provider] = provider_result
    lifecycle = LifecycleResult(provider_results=provider_results, completed=True,
        reservation_evidence=reservation)
    from .lifecycle_projection import finalize_production_batch
    validations = finalize_production_batch(parent_path=parent_path, children=children,
        parent=parent, lifecycle=lifecycle, repository_root=repository_root, evaluated_at=evaluated_at)
    output = {"status": "replayed", "capsule_sha256": expected_capsule_sha256,
        "week_partial": bool(capsule.get("week_partial")),
        "comparison_eligibility": ("ineligible_partial_provider_archive" if capsule.get("week_partial") else "evaluated"),
        "provider_failure_evidence": {provider: capsule["provider_results"][provider]
            for provider in sorted(set(capsule["provider_results"]) - set(archives))},
        "archives": {provider: {"manifest_sha256": archive["manifest_sha256"],
            "completion_generation": archive["completion_generation"]} for provider, archive in archives.items()},
        "validation": {}, "native_roots": {provider: str(path) for provider, path in native_roots.items()}}
    for provider, (validation, summary) in validations.items():
        output["validation"][provider] = {"result": validation.model_dump(mode="json"),
            "summary": summary, "status": validation.validation_status.model_dump(mode="json")}
        if validation.validation_status.data_validity != "valid":
            output["status"] = "replayed_invalid"
    from .campaign_export import export_entry, verify_export
    campaign_id = parent.campaign_id
    if prune_verified_scratch:
        # The CLI verifies this registered entry id against its private prepared
        # stage and archive-pending journal before this API receives it.
        export_root = closed_export_results_root / "closed" / str(closed_export_entry_id) / "export"
    else:
        export_root = (approved_root or repository_root) / "analysis" / "archive-replays" / str(campaign_id)
    entry = {"entry_id": str(campaign_id),
        "run_ids": {provider: child.run_id for provider, child in children.items()},
        "parent_manifest_path": str(parent_path)}
    # The initialized stage may own results/<stage> rather than the legacy
    # repository-wide results root. Derive the export root from the exact
    # restored parent manifest so raw and manifest paths stay paired.
    selection_results_root = (closed_export_results_root if prune_verified_scratch
        else Path(parent_path).resolve(strict=True).parent.parent)
    selection = export_entry({"results_root": str(selection_results_root),
        "repository_root": str(repository_root), "stage_id": "archive-replay", "entries": []},
        entry, export_root)
    if selection is None:
        raise ValueError("validated restored batch did not produce a deterministic export selection")
    if not verify_export(export_root):
        raise ValueError("verified restored batch did not produce an intact F12 export")
    from .analysis import analyze_selection
    first_child = next(iter(children.values()))
    report = analyze_selection(selection,
        analysis_git=first_child.config_provenance.implementation_git)
    report_path = export_root / "analysis-report.json"
    fd = os.open(report_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write((json.dumps(report.payload, sort_keys=True, indent=2) + "\n").encode())
        stream.flush(); os.fsync(stream.fileno())
    output["analysis"] = {"status": "completed", "selection_path": str(selection),
        "selection_sha256": hashlib.sha256(selection.read_bytes()).hexdigest(),
        "report_path": str(report_path), "report_sha256": hashlib.sha256(report_path.read_bytes()).hexdigest()}
    if prune_verified_scratch:
        output["closed_export_entry_id"] = closed_export_entry_id
    if replay_storage_projection is not None:
        output["storage_projection"] = replay_storage_projection
    output["replayed_manifests"] = {
        "parent": {"path": capsule["parent_path"],
            "sha256": hashlib.sha256(parent_path.read_bytes()).hexdigest()},
        "children": {provider: {"path": capsule["child_paths"][provider],
            "sha256": hashlib.sha256(child_paths[provider].read_bytes()).hexdigest()}
            for provider in sorted(child_paths)}}
    if prune_verified_scratch and output["status"] == "replayed":
        prune_targets = []
        for provider, receipt in sorted(archives.items()):
            closed = RetrievalManifest.model_validate(receipt["manifest"]["closed_inventory"])
            native_expected = sorted(({"path": item.destination_path,
                "size_bytes": item.expected_size_bytes, "sha256": item.expected_sha256}
                for item in closed.items), key=lambda row: row["path"])
            manifest = receipt["manifest"]
            archive_root = archive_staging_root / provider / (
                f"{provider}-{manifest['experiment_id']}-{receipt['run_id']}.guest-archive")
            prune_targets.extend(((provider, "archive", archive_root,
                _archive_scratch_inventory(manifest)), (provider, "native", native_roots[provider], native_expected)))
        preflight_error = None
        try:
            for _provider, _kind, target, expected in prune_targets:
                _preflight_scratch(target, expected)
        except (OSError, ValueError) as exc:
            preflight_error = f"{type(exc).__name__}: {exc}"
        prune_rows = []
        if preflight_error is not None:
            output["scratch_prune"] = {"status": "withheld_unverified_scratch",
                "error": preflight_error, "items": []}
        else:
            removed: dict[str, dict[str, Any]] = {}
            for provider, kind, target, expected in prune_targets:
                try:
                    amount = _remove_verified_scratch(target, expected)
                    removed.setdefault(provider, {})[kind] = amount
                except (OSError, ValueError) as exc:
                    prune_rows.append({"provider": provider, "status": "partial_or_retained",
                        "error": f"{type(exc).__name__}: {exc}"})
                    break
            for provider in sorted(archives):
                amounts = removed.get(provider, {})
                if len(amounts) == 2:
                    prune_rows.append({"provider": provider, "status": "pruned",
                        "archive_bytes_removed": amounts["archive"], "native_bytes_removed": amounts["native"]})
            output["scratch_prune"] = {"status": "complete" if len(removed) == len(archives)
                and all(len(rows) == 2 for rows in removed.values()) else "partial", "items": prune_rows}
    elif prune_verified_scratch:
        output["scratch_prune"] = {"status": "withheld_invalid_replay", "items": []}
    else:
        output["scratch_prune"] = {"status": "not_requested", "items": []}
    receipt_root = archive_staging_root / "replay-receipts"
    if receipt_root.exists() and (receipt_root.is_symlink() or not receipt_root.is_dir()):
        raise ValueError("replay receipt destination is not a real directory")
    receipt_root.mkdir(mode=0o700, exist_ok=True)
    receipt_path = receipt_root / f"{expected_capsule_sha256}.json"
    receipt_bytes = (json.dumps(output, sort_keys=True, separators=(",", ":")) + "\n").encode()
    fd = os.open(receipt_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(receipt_bytes); stream.flush(); os.fsync(stream.fileno())
    output["replay_receipt"] = {"path": str(receipt_path),
        "sha256": hashlib.sha256(receipt_bytes).hexdigest(), "bytes": len(receipt_bytes)}
    return output
