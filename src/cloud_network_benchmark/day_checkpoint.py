"""Opt-in, bounded DAY checkpoint sealing and atomic publication primitives.

This module does not start a timer or transport. The lifecycle owner must call
it with source-verified closed chunks and a receiver prefix obtained through
the authenticated transport, inside the already-reserved copy/cleanup budget.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import tempfile
import time
from typing import Any, Mapping, Sequence
from uuid import uuid4


class DayCheckpointError(ValueError):
    pass


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def complete_jsonl_prefix(data: bytes, *, prior_offset: int = 0,
                          prior_prefix_sha256: str | None = None,
                          maximum_bytes: int) -> tuple[bytes, int, str]:
    """Return newly complete JSONL bytes; ignore an incomplete EOF record.

    The source must be append-only. A prior offset and digest bind the prefix
    across checkpoints and make truncation or rewrite fail closed.
    """
    if type(maximum_bytes) is not int or maximum_bytes <= 0 or len(data) > maximum_bytes:
        raise DayCheckpointError("receiver source exceeds the checkpoint byte bound")
    if type(prior_offset) is not int or prior_offset < 0 or prior_offset > len(data):
        raise DayCheckpointError("receiver source is shorter than its prior verified offset")
    if prior_offset and (prior_prefix_sha256 is None or _sha(data[:prior_offset]) != prior_prefix_sha256):
        raise DayCheckpointError("receiver source changed before its prior verified offset")
    end = data.rfind(b"\n") + 1
    if end < prior_offset:
        raise DayCheckpointError("receiver source no longer contains the prior complete prefix")
    delta = data[prior_offset:end]
    for line in delta.splitlines():
        if not line:
            continue
        try:
            value = json.loads(line, parse_constant=lambda token: (_ for _ in ()).throw(ValueError(token)))
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
            raise DayCheckpointError("complete receiver JSONL prefix contains an invalid record") from exc
        if not isinstance(value, dict):
            raise DayCheckpointError("receiver JSONL record must be an object")
    return delta, end, _sha(data[:end])


def publish_checkpoint(*, destination_root: Path, identity: Mapping[str, Any],
        source_offsets: Mapping[str, int], source_prefix_sha256: Mapping[str, str],
        files: Mapping[str, bytes], command_provenance: Sequence[Mapping[str, Any]],
        sequence: int = 1, previous_checkpoint_id: str | None = None,
        source_bytes_read: int = 0, maximum_source_bytes: int | None = None,
        copy_started_at: datetime, copy_finished_at: datetime, maximum_bytes: int,
        maximum_duration_seconds: float, maximum_io_bytes_per_second: float,
        cleanup_deadline_epoch: float,
        monotonic_started: float, monotonic_finished: float) -> Path:
    """Atomically publish one immutable checkpoint and retain all predecessors."""
    candidate_root = Path(destination_root).absolute()
    if candidate_root.is_symlink() or not candidate_root.is_dir():
        raise DayCheckpointError("checkpoint destination must be an existing real directory")
    root = candidate_root.resolve(strict=True)
    if (type(maximum_bytes) is not int or maximum_bytes <= 0
            or not isinstance(maximum_duration_seconds, (int, float))
            or not math.isfinite(maximum_duration_seconds) or maximum_duration_seconds <= 0
            or not isinstance(maximum_io_bytes_per_second, (int, float))
            or not math.isfinite(maximum_io_bytes_per_second) or maximum_io_bytes_per_second <= 0):
        raise DayCheckpointError("checkpoint byte, duration and I/O bounds must be positive")
    if copy_started_at.tzinfo is None or copy_finished_at.tzinfo is None:
        raise DayCheckpointError("copy window timestamps must be timezone-aware")
    if copy_finished_at < copy_started_at or monotonic_finished < monotonic_started:
        raise DayCheckpointError("copy window is reversed")
    duration = monotonic_finished - monotonic_started
    if (not math.isfinite(monotonic_started) or not math.isfinite(monotonic_finished)
            or duration > maximum_duration_seconds or not math.isfinite(cleanup_deadline_epoch)
            or time.time() > cleanup_deadline_epoch):
        raise DayCheckpointError("checkpoint exceeded its duration or original cleanup deadline")
    if not files or sum(map(len, files.values())) > maximum_bytes:
        raise DayCheckpointError("checkpoint payload exceeds its byte bound")
    byte_count = sum(map(len, files.values()))
    if (type(source_bytes_read) is not int or source_bytes_read < 0
            or maximum_source_bytes is not None
                and (type(maximum_source_bytes) is not int or maximum_source_bytes <= 0
                     or source_bytes_read > maximum_source_bytes)):
        raise DayCheckpointError("checkpoint source I/O exceeds its byte bound")
    io_rate = byte_count / duration if duration > 0 else (float("inf") if byte_count else 0.0)
    if io_rate > maximum_io_bytes_per_second:
        raise DayCheckpointError("checkpoint payload exceeds its I/O rate bound")
    if set(source_offsets) != set(files) or set(source_prefix_sha256) != set(files):
        raise DayCheckpointError("every checkpoint file requires a source offset and prefix digest")
    if not command_provenance:
        raise DayCheckpointError("checkpoint requires source command provenance")
    if type(sequence) is not int or sequence < 1 or (sequence == 1) != (previous_checkpoint_id is None):
        raise DayCheckpointError("checkpoint sequence and predecessor identity are inconsistent")
    safe_files: dict[str, bytes] = {}
    for relative, data in files.items():
        path = Path(relative)
        if (not relative or path.is_absolute() or ".." in path.parts or path.as_posix() != relative
                or not re.fullmatch(r"[A-Za-z0-9._/-]+", relative) or not isinstance(data, bytes)):
            raise DayCheckpointError("checkpoint file path or content is invalid")
        safe_files[relative] = data
    checkpoint_id = uuid4().hex
    temp = Path(tempfile.mkdtemp(prefix=".day-checkpoint-", dir=root))
    try:
        entries = []
        for relative, data in sorted(safe_files.items()):
            target = temp / relative
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with target.open("xb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            target.chmod(0o400)
            entries.append({"path": relative, "size_bytes": len(data), "sha256": _sha(data),
                "source_offset": source_offsets[relative],
                "source_prefix_sha256": source_prefix_sha256[relative]})
        manifest = {"schema_version": 1, "checkpoint_id": checkpoint_id,
            "identity": dict(identity), "sequence": sequence,
            "previous_checkpoint_id": previous_checkpoint_id, "files": entries,
            "command_provenance": list(command_provenance),
            "copy_window": {"started_at": copy_started_at.astimezone(timezone.utc).isoformat(),
                "finished_at": copy_finished_at.astimezone(timezone.utc).isoformat(),
                "monotonic_duration_seconds": duration, "bytes": byte_count,
                "io_bytes_per_second": io_rate, "source_bytes_read": source_bytes_read},
            "maximum_bytes": maximum_bytes, "maximum_duration_seconds": maximum_duration_seconds,
            "maximum_io_bytes_per_second": maximum_io_bytes_per_second,
            "maximum_source_bytes": maximum_source_bytes}
        manifest_bytes = (json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n").encode()
        with (temp / "manifest.json").open("xb") as stream:
            stream.write(manifest_bytes)
            stream.flush()
            os.fsync(stream.fileno())
        (temp / "manifest.json").chmod(0o400)
        for directory, _dirs, _files in os.walk(temp, topdown=False):
            fd = os.open(directory, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
            if Path(directory) != temp:
                Path(directory).chmod(0o500)
        final = root / checkpoint_id
        os.rename(temp, final)
        final.chmod(0o500)
        fd = os.open(root, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        return final
    except BaseException:
        shutil.rmtree(temp, ignore_errors=True)
        raise


def reconstruct_checkpoint_chain(destination_root: Path, *, identity: Mapping[str, Any]) -> dict[str, bytes]:
    """Verify and reconstruct cumulative source bytes from one identity-bound chain."""
    root = Path(destination_root).resolve(strict=True)
    manifests = []
    for child in root.iterdir():
        if child.is_symlink() or not child.is_dir() or child.name.startswith("."):
            continue
        manifest_path = child / "manifest.json"
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if manifest.get("identity") == dict(identity):
            manifests.append(manifest)
    manifests.sort(key=lambda row: row.get("sequence", 0))
    if not manifests:
        raise DayCheckpointError("no matching checkpoint chain exists")
    combined: dict[str, bytearray] = {}
    previous_id = None
    for sequence, manifest in enumerate(manifests, 1):
        if (manifest.get("sequence") != sequence
                or manifest.get("previous_checkpoint_id") != previous_id):
            raise DayCheckpointError("checkpoint chain sequence or predecessor is broken")
        base = root / manifest["checkpoint_id"]
        for row in manifest.get("files", []):
            relative = row.get("path")
            target = base / relative
            if target.is_symlink() or not target.is_file():
                raise DayCheckpointError("checkpoint chain file is missing or unsafe")
            data = target.read_bytes()
            if len(data) != row.get("size_bytes") or _sha(data) != row.get("sha256"):
                raise DayCheckpointError("checkpoint chain file digest mismatch")
            prior = combined.setdefault(relative, bytearray())
            prior.extend(data)
            if len(prior) != row.get("source_offset") or _sha(bytes(prior)) != row.get("source_prefix_sha256"):
                raise DayCheckpointError("checkpoint source prefix offset or hash mismatch")
        previous_id = manifest.get("checkpoint_id")
    return {path: bytes(data) for path, data in combined.items()}


def checkpoint_chain_state(destination_root: Path, *, identity: Mapping[str, Any]) -> dict[str, Any]:
    """Return the verified append state so a restarted controller can resume safely."""
    recovered = reconstruct_checkpoint_chain(destination_root, identity=identity)
    root = Path(destination_root).resolve(strict=True)
    manifests = []
    for child in root.iterdir():
        if child.is_symlink() or not child.is_dir() or child.name.startswith("."):
            continue
        try:
            row = json.loads((child / "manifest.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if row.get("identity") == dict(identity):
            manifests.append(row)
    manifests.sort(key=lambda row: row.get("sequence", 0))
    offsets, hashes = {}, {}
    for manifest in manifests:
        for entry in manifest.get("files", []):
            path = entry["path"]
            offsets[path] = entry["source_offset"]
            hashes[path] = entry["source_prefix_sha256"]
    if set(offsets) != set(recovered):
        raise DayCheckpointError("latest checkpoint does not bind every reconstructed source")
    latest = manifests[-1]
    return {"sequence": latest["sequence"], "checkpoint_id": latest["checkpoint_id"],
        "offsets": offsets, "hashes": hashes}
