"""Project immutable DAY checkpoint bytes without rewriting source artifact records."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import tempfile
from typing import Any, Mapping, Sequence

from .contracts.artifacts import ArtifactRecord, SealedPrefixReceipt, resolve_artifact_path
from .contracts.common import VmRole
from .contracts.validation import ValidatorInput
from .day_checkpoint import DayCheckpointError, reconstruct_checkpoint_chain


_PREFIX_KINDS = {"sockperf-csv", "iperf3-client-jsonl", "iperf3-server-jsonl",
    "sockperf-observation-stderr", "iperf3-observation-stderr"}


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _record_hash(record: ArtifactRecord) -> str:
    raw = json.dumps(record.model_dump(mode="json"), sort_keys=True,
        separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return _sha(raw)


def _command_id(command: Any) -> str | None:
    return (command.result.get("action_id") or command.request.get("action_id"))


def _jsonl_records(raw: bytes) -> list[dict[str, Any]]:
    if not raw or not raw.endswith(b"\n"):
        raise DayCheckpointError("sealed native JSONL prefix must end at a complete record")
    rows = []
    for line in raw.splitlines():
        try:
            value = json.loads(line, parse_constant=lambda item: (_ for _ in ()).throw(ValueError(item)))
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
            raise DayCheckpointError("sealed native JSONL prefix contains an invalid complete record") from exc
        if not isinstance(value, dict):
            raise DayCheckpointError("sealed native JSONL events must be objects")
        rows.append(value)
    return rows


def _required_command_ids(record: ArtifactRecord) -> list[str]:
    role = str(getattr(record.producer, "value", record.producer))
    if record.kind == "sockperf-csv":
        if role != "vm_a" or not record.unit_id:
            raise DayCheckpointError("RTT checkpoint artifact must identify its VM-A probe unit")
        return [f"sockperf-{record.unit_id}"]
    if record.kind == "iperf3-client-jsonl":
        if role != "vm_a" or not record.unit_id:
            raise DayCheckpointError("iperf client checkpoint must identify its VM-A day unit")
        return [f"iperf3-{record.unit_id}"]
    if record.kind == "iperf3-server-jsonl":
        if role != "vm_b" or record.unit_id is not None:
            raise DayCheckpointError("iperf receiver checkpoint must be deployment-scoped VM-B output")
        return ["f02r-vm_b-listener-iperf3"]
    if record.kind == "sockperf-observation-stderr":
        if role != "vm_a" or not record.unit_id:
            raise DayCheckpointError("Sockperf observation prefix must identify its VM-A probe unit")
        return [f"sockperf-{record.unit_id}"]
    if record.kind == "iperf3-observation-stderr":
        if role == "vm_a" and record.unit_id:
            return [f"iperf3-{record.unit_id}"]
        if role == "vm_b" and record.unit_id is None:
            return ["f02r-vm_b-listener-iperf3"]
        raise DayCheckpointError("iperf observation prefix identity is unsupported")
    raise DayCheckpointError("checkpoint source kind is outside the DAY native prefix allowlist")


def _matching_snapshot_path(manifest: Mapping[str, Any], relative: str, role: str,
                             artifact_path: str) -> str:
    rows = [item for item in manifest.get("command_provenance", [])
        if isinstance(item, Mapping) and item.get("kind") == "source_snapshot"
        and item.get("role") == role and isinstance(item.get("path"), str)]
    matches = []
    target_parts = PurePosixPath(artifact_path).parts
    for row in rows:
        source = PurePosixPath(row["path"])
        if (source.is_absolute() and len(source.parts) >= len(target_parts)
                and source.parts[-len(target_parts):] == target_parts):
            matches.append(row["path"])
    if len(matches) != 1:
        raise DayCheckpointError(f"checkpoint source path does not resolve uniquely for {relative}")
    return matches[0]


def _manifest_for_file(checkpoint_root: Path, identity: Mapping[str, Any], relative: str) -> Mapping[str, Any]:
    candidates = []
    for child in checkpoint_root.iterdir():
        if child.name.startswith(".") or child.is_symlink() or not child.is_dir():
            continue
        try:
            manifest = json.loads((child / "manifest.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if manifest.get("identity") != dict(identity):
            continue
        if any(row.get("path") == relative for row in manifest.get("files", [])
                if isinstance(row, Mapping)):
            candidates.append(manifest)
    if not candidates:
        raise DayCheckpointError("no source-bound checkpoint manifest covers the artifact")
    return max(candidates, key=lambda row: row.get("sequence", 0))


def _receipt(*, manifest: Mapping[str, Any], file_row: Mapping[str, Any],
             relative: str, source_path: str, record: ArtifactRecord,
             command_action_ids: Sequence[str], raw: bytes,
             value: ValidatorInput) -> SealedPrefixReceipt:
    role = relative.split("/", 1)[0]
    started = manifest.get("copy_window", {}).get("started_at")
    finished = manifest.get("copy_window", {}).get("finished_at")
    return SealedPrefixReceipt(schema_version=1,
        checkpoint_id=manifest["checkpoint_id"], checkpoint_sequence=manifest["sequence"],
        run_id=value.identity.run_id, deployment_id=value.identity.deployment_id,
        provider=value.provider, artifact_id=record.artifact_id, path=record.path,
        kind=record.kind, producer=record.producer, source_role=VmRole(role),
        unit_id=record.unit_id, artifact_record_sha256=_record_hash(record),
        source_path=source_path, source_offset=file_row["source_offset"],
        source_prefix_sha256=file_row["source_prefix_sha256"],
        copied_size_bytes=len(raw), copied_sha256=_sha(raw),
        command_action_ids=list(command_action_ids), copy_started_at=started,
        copy_finished_at=finished)


def project_checkpoint_sources(checkpoint_root: Path, value: ValidatorInput,
                               destination_root: Path) -> tuple[ValidatorInput, tuple[SealedPrefixReceipt, ...]]:
    """Build a separate replay tree and attach typed receipts for checkpointed native prefixes.

    The original ArtifactRecord objects and their complete-file hashes are preserved byte for
    byte. Receipt-aware validation authorizes only the exact checkpoint prefix materialized in
    the replay tree. No source file under the original child result root is modified.
    """
    if value.mode != "diagnostic_day":
        raise DayCheckpointError("checkpoint prefix projection is diagnostic_day only")
    source_root = Path(value.child_result_root).resolve(strict=True)
    target_root = Path(destination_root).absolute()
    if target_root.exists() or target_root.is_symlink():
        raise DayCheckpointError("checkpoint replay destination must be new")
    identity = {"run_id": value.identity.run_id, "deployment_id": value.identity.deployment_id,
        "provider": str(getattr(value.provider, "value", value.provider))}
    checkpoint_root = Path(checkpoint_root).resolve(strict=True)
    if source_root == checkpoint_root or source_root in checkpoint_root.parents or checkpoint_root in source_root.parents:
        raise DayCheckpointError("checkpoint source and result trees must be disjoint")
    recovered = reconstruct_checkpoint_chain(checkpoint_root, identity=identity)
    manifests = {}
    for relative, raw in recovered.items():
        manifest = _manifest_for_file(checkpoint_root, identity, relative)
        file_row = next(row for row in manifest["files"] if row["path"] == relative)
        if (len(raw) != file_row["source_offset"]
                or _sha(raw) != file_row["source_prefix_sha256"]):
            raise DayCheckpointError("reconstructed checkpoint differs from its sealed source prefix")
        manifests[relative] = (manifest, file_row)

    records_by_source = {}
    for relative in recovered:
        if "/" not in relative:
            continue
        role, artifact_path = relative.split("/", 1)
        matches = [record for record in value.artifact_records
            if record.path == artifact_path and record.kind in _PREFIX_KINDS
            and str(getattr(record.producer, "value", record.producer)) == role]
        if len(matches) > 1:
            raise DayCheckpointError("checkpoint prefix maps to ambiguous original artifact records")
        if matches:
            records_by_source[relative] = matches[0]

    shutil.copytree(source_root, target_root, symlinks=True)
    receipts = []
    try:
        for relative, (manifest, file_row) in manifests.items():
            role, artifact_path = relative.split("/", 1)
            target = target_root / artifact_path
            if target.is_symlink():
                raise DayCheckpointError("checkpoint projection refuses a symlinked artifact destination")
            raw = recovered[relative]
            record = records_by_source.get(relative)
            if record is None:
                # Clock snapshots and other evidence remain sealed in the checkpoint
                # chain, but are not projected over a complete-file ArtifactRecord.
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            fd, temp_name = tempfile.mkstemp(prefix=".day-prefix-", dir=target.parent)
            temp = Path(temp_name)
            try:
                os.fchmod(fd, 0o600)
                with os.fdopen(fd, "wb") as stream:
                    stream.write(raw)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temp, target)
            finally:
                temp.unlink(missing_ok=True)
            source_path = _matching_snapshot_path(manifest, relative, role, artifact_path)
            ids = _required_command_ids(record)
            observed = {_command_id(command) for command in value.commands}
            if not set(ids) <= observed:
                raise DayCheckpointError("checkpoint source command does not match existing command evidence")
            if record.kind.endswith("jsonl"):
                rows = _jsonl_records(raw)
                if record.kind == "iperf3-client-jsonl":
                    if rows[0].get("event") != "start":
                        raise DayCheckpointError("checkpointed client source must retain its native start record")
                else:
                    if not any(row.get("event") == "start" for row in rows):
                        raise DayCheckpointError("checkpointed receiver source must retain a native start record")
            elif record.kind.endswith("observation-stderr"):
                from io import BytesIO
                from .acquisition import parse_observation_stream
                if not any(True for _ in parse_observation_stream(BytesIO(raw))):
                    raise DayCheckpointError("checkpointed observation source contains no complete provenance records")
            receipt = _receipt(manifest=manifest, file_row=file_row, relative=relative,
                source_path=source_path, record=record, command_action_ids=ids,
                raw=raw, value=value)
            receipts.append(receipt)

        # The client start and receiver prefix must describe one native iperf session.
        client = next((record for record in records_by_source.values()
            if record.kind == "iperf3-client-jsonl"), None)
        receiver = next((record for record in records_by_source.values()
            if record.kind == "iperf3-server-jsonl"), None)
        if client is not None and receiver is not None:
            from .acquisition import _native_start
            client_path = resolve_artifact_path(target_root, client.path)
            receiver_path = resolve_artifact_path(target_root, receiver.path)
            client_rows = _jsonl_records(client_path.read_bytes())
            receiver_rows = _jsonl_records(receiver_path.read_bytes())
            client_start = _native_start(client_rows[0])
            cookie = client_start.get("cookie") if client_start is not None else None
            if not isinstance(cookie, str) or not cookie or not any(
                    (start := _native_start(row)) is not None and start.get("cookie") == cookie
                    for row in receiver_rows if row.get("event") == "start"):
                raise DayCheckpointError("checkpointed client and receiver prefixes do not share an iperf cookie")
        replay = value.model_copy(update={"child_result_root": str(target_root),
            "sealed_prefix_receipts": [*value.sealed_prefix_receipts, *receipts]})
        if receipts:
            from .acquisition import _parse_build_identity, bind_acquisition_sources
            from .contracts.common import Evidence
            from .bootstrap import BuildObservation
            builds = []
            for record in replay.artifact_records:
                if record.kind != "build-identity" or record.retrieval_state != "verified":
                    continue
                record.verify_materialized_file(target_root)
                raw = resolve_artifact_path(target_root, record.path).read_bytes()
                identity_row = _parse_build_identity(raw)
                builds.append(BuildObservation(role=str(getattr(record.producer, "value", record.producer)),
                    tool=str(identity_row["tool"]), source_reference=str(identity_row["source_reference"]),
                    source_sha256=str(identity_row["source_sha256"]), compiler_version=str(identity_row["compiler_version"]),
                    binary_path=str(identity_row["binary_path"]), binary_version=str(identity_row["binary_version"]),
                    binary_sha256=str(identity_row["binary_sha256"]),
                    capabilities=str(identity_row["capabilities"]).split(","), artifact_id=record.artifact_id,
                    upstream_commit=str(identity_row["upstream_commit"]), patch_path=str(identity_row["patch_path"]),
                    patch_sha256=str(identity_row["patch_sha256"]),
                    build_configuration=str(identity_row["build_configuration"]),
                    observation_capability=str(identity_row["observation_capability"]),
                    observation_semantics=str(identity_row["observation_semantics"]), identity_bytes=raw.decode("utf-8")))
            mappings = [mapping for timing in replay.timings for mapping in timing.clock_mappings]
            sources = bind_acquisition_sources(child_root=target_root, run_identity=replay.identity,
                commands=replay.commands, build_evidence=builds,
                source_artifact_records=replay.artifact_records,
                receiver_command_evidence=replay.commands, clock_mappings=mappings,
                sealed_prefix_receipts=receipts)
            unit_by_id = {item.unit_id: item for item in replay.measurement_units}
            projected_timings = []
            for timing in replay.timings:
                unit = unit_by_id.get(timing.unit_id)
                selected = [source for source in sources
                    if source.tool == "iperf3" and unit is not None and unit.kind == "continuous_day"
                    or source.tool == "sockperf" and source.native_artifact_ids
                    and any(record.artifact_id == source.native_artifact_ids[0]
                        and record.unit_id == timing.unit_id for record in replay.artifact_records)]
                projected_timings.append(timing.model_copy(update={
                    "acquisition_sources": Evidence(value=selected) if selected else timing.acquisition_sources}))
            replay = replay.model_copy(update={"timings": projected_timings})
        return replay, tuple(receipts)
    except BaseException:
        shutil.rmtree(target_root, ignore_errors=True)
        raise


def verify_materialized_prefix(record: ArtifactRecord, receipt: SealedPrefixReceipt,
        child_root: Path, *, commands: Sequence[Any], identity: Mapping[str, Any]) -> None:
    """Validate one exact projected prefix against the unchanged source record and command set."""
    if (receipt.artifact_id != record.artifact_id or receipt.path != record.path
            or receipt.kind != record.kind or receipt.producer != record.producer
            or receipt.unit_id != record.unit_id or receipt.deployment_id != record.deployment_id
            or receipt.artifact_record_sha256 != _record_hash(record)
            or receipt.run_id != identity.get("run_id")
            or receipt.deployment_id != identity.get("deployment_id")
            or str(getattr(receipt.provider, "value", receipt.provider)) != identity.get("provider")):
        raise DayCheckpointError("sealed prefix receipt does not match the unchanged source artifact")
    source_parts = PurePosixPath(receipt.source_path).parts
    artifact_parts = PurePosixPath(record.path).parts
    if (len(source_parts) < len(artifact_parts)
            or source_parts[-len(artifact_parts):] != artifact_parts):
        raise DayCheckpointError("sealed prefix guest source path does not match the artifact path")
    actual_command_ids = {_command_id(command) for command in commands}
    if not set(receipt.command_action_ids) <= actual_command_ids:
        raise DayCheckpointError("sealed prefix receipt command references are unavailable")
    path = resolve_artifact_path(child_root, record.path)
    raw = path.read_bytes()
    if (len(raw) != receipt.copied_size_bytes or len(raw) != receipt.source_offset
            or _sha(raw) != receipt.copied_sha256 or _sha(raw) != receipt.source_prefix_sha256):
        raise DayCheckpointError("projected bytes do not match sealed prefix size and digests")
    if record.kind.endswith("jsonl"):
        _jsonl_records(raw)
    elif record.kind.endswith("observation-stderr"):
        from io import BytesIO
        from .acquisition import parse_observation_stream
        if not any(True for _ in parse_observation_stream(BytesIO(raw))):
            raise DayCheckpointError("projected observation prefix contains no complete provenance records")


def verify_artifact_or_prefix(record: ArtifactRecord, child_root: Path, *,
        receipts: Sequence[SealedPrefixReceipt], commands: Sequence[Any],
        identity: Mapping[str, Any]) -> None:
    matches = [item for item in receipts
        if item.artifact_id == record.artifact_id and item.path == record.path]
    if not matches:
        record.verify_materialized_file(child_root)
        return
    if len(matches) != 1:
        raise DayCheckpointError("artifact has ambiguous sealed prefix receipts")
    verify_materialized_prefix(record, matches[0], child_root,
        commands=commands, identity=identity)
