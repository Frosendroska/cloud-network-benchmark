"""DAY checkpoint cadence gate and source-bound publication orchestration."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import json
import os
import threading
import time
import tempfile
import uuid
from typing import Any, Callable, Mapping

from .day_checkpoint import DayCheckpointError, checkpoint_chain_state, publish_checkpoint


class DayCheckpointCoordinator:
    """Make at most one bounded acquisition attempt per configured DAY cadence."""

    def __init__(self, settings: Mapping[str, Any], *, monotonic: Callable[[], float] = time.monotonic,
                 utc_now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
                 acquire: Callable[..., Mapping[str, Any]]) -> None:
        self.settings = dict(settings)
        self.monotonic, self.utc_now, self.acquire = monotonic, utc_now, acquire
        self._lock = threading.Lock()
        self._states: dict[str, dict[str, Any]] = {}

    def _begin_attempt(self, root: Path, identity: Mapping[str, Any]) -> Path:
        attempt_dir = root / ".day-checkpoint-attempt-budget"
        attempt_dir.mkdir(mode=0o700, exist_ok=True)
        deployment_id = str(identity["deployment_id"])
        prior = []
        for path in attempt_dir.glob(f"{deployment_id}-*.attempt.json"):
            try:
                row = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                raise DayCheckpointError("checkpoint attempt ledger is unreadable") from None
            if row.get("deployment_id") != deployment_id:
                raise DayCheckpointError("checkpoint attempt ledger identity differs")
            prior.append(path)
        maximum_attempts = self.settings.get("maximum_attempts")
        if type(maximum_attempts) is not int or maximum_attempts != 110 or len(prior) >= maximum_attempts:
            raise DayCheckpointError("DAY checkpoint exhausted its durable per-provider attempt ceiling")
        attempt_id = uuid.uuid4().hex
        path = attempt_dir / f"{deployment_id}-{len(prior)+1:03d}-{attempt_id}.attempt.json"
        payload = {"schema_version": 1, "attempt_id": attempt_id,
            "run_id": identity["run_id"], "deployment_id": deployment_id,
            "provider": identity["provider"], "attempt": len(prior) + 1,
            "maximum_attempts": maximum_attempts, "status": "started",
            "started_at": self.utc_now().astimezone(timezone.utc).isoformat()}
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(payload, stream, sort_keys=True, separators=(",", ":"))
                stream.write("\n"); stream.flush(); os.fsync(stream.fileno())
        except BaseException:
            path.unlink(missing_ok=True)
            raise
        return path

    def _finish_attempt(self, path: Path | None, status: str, checkpoint_id: str | None = None) -> None:
        if path is None:
            return
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload["status"] = status
        payload["finished_at"] = self.utc_now().astimezone(timezone.utc).isoformat()
        if checkpoint_id is not None:
            payload["checkpoint_id"] = checkpoint_id
        fd, name = tempfile.mkstemp(prefix=".attempt-update-", dir=path.parent)
        temp = Path(name)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(payload, stream, sort_keys=True, separators=(",", ":"))
                stream.write("\n"); stream.flush(); os.fsync(stream.fileno())
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)

    def mark_failed(self, deployment_id: str) -> None:
        with self._lock:
            state = self._states.get(deployment_id)
            path = state.get("attempt_path") if state else None
            if state is not None:
                state["attempt_path"] = None
        self._finish_attempt(path, "failed")

    def __call__(self, *, identity: Mapping[str, Any], progress: Mapping[str, Any],
                 deadline: Any, context: Mapping[str, Any] | None = None) -> Path | None:
        if not self.settings.get("enabled", False):
            return None
        run_id, deployment_id = identity.get("run_id"), identity.get("deployment_id")
        if not isinstance(run_id, str) or not isinstance(deployment_id, str):
            raise DayCheckpointError("checkpoint requires exact run and deployment identity")
        day_rows = [row for row in progress.get("command_journal", [])
            if row.get("unit_id") == "diagnostic-day"]
        if not day_rows:
            return None
        now = self.monotonic()
        with self._lock:
            state = self._states.get(deployment_id)
            if state is None:
                state = {"next_at": now, "sequence": 0, "previous_checkpoint_id": None,
                    "offsets": {}, "hashes": {}}
                root = Path(self.settings["destination_root"])
                if any(item.is_dir() and not item.name.startswith(".") for item in root.iterdir()):
                    try:
                        recovered = checkpoint_chain_state(root, identity=dict(identity))
                    except DayCheckpointError as exc:
                        if str(exc) != "no matching checkpoint chain exists":
                            raise
                    else:
                        state.update(sequence=recovered["sequence"],
                            previous_checkpoint_id=recovered["checkpoint_id"],
                            offsets=recovered["offsets"], hashes=recovered["hashes"])
                self._states[deployment_id] = state
            if now < state["next_at"]:
                return None
            # Advance before I/O so an interrupted attempt is never retried in
            # a tight F03 poll loop. The next attempt belongs to the next cadence.
            state["next_at"] = now + self.settings["cadence_seconds"]
        started_mono, started_utc = self.monotonic(), self.utc_now().astimezone(timezone.utc)
        remaining = deadline.remaining(self.monotonic, cleanup=True)
        if remaining <= 0 or remaining < self.settings["maximum_transfer_seconds"]:
            raise DayCheckpointError("checkpoint transfer does not fit the original active deadline")
        attempt_path = self._begin_attempt(Path(self.settings["destination_root"]), identity)
        with self._lock:
            state["attempt_path"] = attempt_path
        payload = self.acquire(identity=identity, progress=progress, deadline=deadline,
            context=dict(context or {}),
            offsets=dict(state["offsets"]), prefix_hashes=dict(state["hashes"]),
            maximum_source_bytes=self.settings["maximum_source_bytes"],
            maximum_checkpoint_bytes=self.settings["maximum_checkpoint_bytes"],
            maximum_transfer_seconds=min(remaining, self.settings["maximum_transfer_seconds"]))
        finished_mono, finished_utc = self.monotonic(), self.utc_now().astimezone(timezone.utc)
        files = payload["files"]
        offsets, hashes = payload["source_offsets"], payload["source_prefix_sha256"]
        commands = payload["command_provenance"]
        if not files:
            self._finish_attempt(attempt_path, "no_new_sources")
            with self._lock:
                state["attempt_path"] = None
            return None
        duration = finished_mono - started_mono
        if duration <= 0 or duration > self.settings["maximum_transfer_seconds"]:
            raise DayCheckpointError("checkpoint exceeded its configured transfer duration")
        checkpoint = publish_checkpoint(destination_root=Path(self.settings["destination_root"]),
            identity=dict(identity), source_offsets=offsets, source_prefix_sha256=hashes,
            files=files, command_provenance=commands, sequence=state["sequence"] + 1,
            previous_checkpoint_id=state["previous_checkpoint_id"],
            source_bytes_read=int(payload.get("source_read_bytes", 0)),
            maximum_source_bytes=self.settings["maximum_source_bytes"],
            copy_started_at=started_utc, copy_finished_at=finished_utc,
            maximum_bytes=self.settings["maximum_checkpoint_bytes"],
            maximum_duration_seconds=self.settings["maximum_transfer_seconds"],
            maximum_io_bytes_per_second=self.settings["maximum_io_bytes_per_second"],
            cleanup_deadline_epoch=(deadline.cap_expires_at.timestamp()
                - deadline.cleanup_reserve_seconds),
            monotonic_started=started_mono, monotonic_finished=finished_mono)
        self._finish_attempt(attempt_path, "published", checkpoint.name)
        with self._lock:
            state["sequence"] += 1
            state["previous_checkpoint_id"] = checkpoint.name
            state["offsets"].update(offsets)
            state["hashes"].update(hashes)
            state["attempt_path"] = None
        return checkpoint


def build_day_checkpoint_callback(settings: Mapping[str, Any], *, acquire: Callable[..., Mapping[str, Any]],
                                  monotonic: Callable[[], float] = time.monotonic,
                                  utc_now: Callable[[], datetime] = lambda: datetime.now(timezone.utc)):
    """Adapt lifecycle callback arguments to the source-bound coordinator."""
    coordinator = DayCheckpointCoordinator(settings, monotonic=monotonic, utc_now=utc_now,
        acquire=acquire)

    def record_failure(connection, exc, attempted_at):
        root = Path(settings["destination_root"])
        attempts = root / ".day-checkpoint-attempts"
        attempts.mkdir(mode=0o700, exist_ok=True)
        now = utc_now().astimezone(timezone.utc)
        name = f"{connection.run_id}-{connection.deployment_id}-{now.strftime('%Y%m%dT%H%M%S%fZ')}.json"
        payload = {"schema_version": 1, "run_id": connection.run_id,
            "deployment_id": connection.deployment_id, "provider": connection.provider,
            "attempted_at": attempted_at.isoformat(), "finished_at": now.isoformat(),
            "status": "failed", "checkpoint_published": False,
            "failure_type": type(exc).__name__, "failure_message": str(exc)[:240]}
        fd, raw_path = tempfile.mkstemp(prefix=".attempt-", dir=attempts)
        temp = Path(raw_path)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(payload, stream, sort_keys=True, separators=(",", ":"))
                stream.write("\n"); stream.flush(); os.fsync(stream.fileno())
            os.replace(temp, attempts / name)
        finally:
            temp.unlink(missing_ok=True)

    def callback(deployment, pair, connection, bootstrap, diagnostics, progress, deadline):
        if not settings.get("enabled", False):
            return None
        attempted_at = utc_now().astimezone(timezone.utc)
        try:
            return coordinator(identity={"run_id": connection.run_id,
                    "deployment_id": connection.deployment_id, "provider": connection.provider},
                progress=progress, deadline=deadline, context={"deployment": deployment,
                    "pair": pair, "connection": connection, "bootstrap": bootstrap,
                    "diagnostics": diagnostics})
        except Exception as exc:
            coordinator.mark_failed(connection.deployment_id)
            record_failure(connection, exc, attempted_at)
            return None
    return callback
