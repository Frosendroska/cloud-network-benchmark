"""Small local process and clock boundary for the V2 measurement runner."""
from __future__ import annotations

import queue
import math
import subprocess
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import BinaryIO, Callable, Mapping, Optional, Protocol, Sequence

from .contracts import CommandOutcome, CommandRequest, CommandResult

_EVENT_RECHECK_SECONDS = 0.1


class MeasurementClock(Protocol):
    def monotonic(self) -> float: ...
    def utc_now(self) -> datetime: ...
    def wait_until(self, deadline_monotonic: float) -> None: ...


class SystemMeasurementClock:
    def monotonic(self) -> float:
        return time.monotonic()

    def utc_now(self) -> datetime:
        return datetime.now(timezone.utc)

    def wait_until(self, deadline_monotonic: float) -> None:
        remaining = deadline_monotonic - self.monotonic()
        if remaining <= 0:
            raise TimeoutError("measurement deadline exhausted")
        time.sleep(remaining)


@dataclass(frozen=True)
class ProcessEvent:
    handle: "LocalProcess"
    channel: str
    text: str
    monotonic: float
    utc: datetime


@dataclass(eq=False)
class LocalProcess:
    request: CommandRequest
    process: subprocess.Popen[bytes]
    started_monotonic: float
    started_at: datetime
    stdout_file: BinaryIO
    stderr_file: BinaryIO
    events: "queue.Queue[ProcessEvent]"
    preview_limit: int
    observer_record: Mapping[str, object] | None = None
    observer_callback: Callable[[Mapping[str, object]], None] | None = None
    observer_errors: list[str] = field(default_factory=list)
    preview: dict[str, bytearray] = field(default_factory=lambda: {"stdout": bytearray(), "stderr": bytearray()})
    stream_errors: list[str] = field(default_factory=list)
    threads: list[threading.Thread] = field(default_factory=list)
    result: Optional[CommandResult] = None
    finished_at: Optional[datetime] = None
    finished_monotonic: Optional[float] = None


class MeasurementProcesses(Protocol):
    def start(self, request: CommandRequest, *, stdout_path: Path, stderr_path: Path) -> object: ...
    def next_event(self, handles: Sequence[object], deadline_monotonic: float) -> Optional[ProcessEvent]: ...
    def poll(self, handle: object) -> Optional[CommandResult]: ...
    def stop(self, handle: object, deadline_monotonic: float) -> CommandResult: ...


class LocalMeasurementProcesses:
    """Shell-free Popen runner which saves full streams while retaining bounded previews."""

    def __init__(self, clock: MeasurementClock, *, preview_bytes: int = 8192,
                 observer_callback: Callable[[Mapping[str, object]], None] | None = None,
                 proc_root: Path = Path("/proc"), finalization_grace_seconds: float | None = None) -> None:
        self.clock = clock
        self.preview_bytes = preview_bytes
        self.observer_callback = observer_callback
        self.proc_root = Path(proc_root)
        self.finalization_grace_seconds = finalization_grace_seconds
        self._events: "queue.Queue[ProcessEvent]" = queue.Queue(maxsize=32)

    def start(self, request: CommandRequest, *, stdout_path: Path, stderr_path: Path) -> LocalProcess:
        stdout_path.parent.mkdir(parents=True, exist_ok=True)
        stderr_path.parent.mkdir(parents=True, exist_ok=True)
        out = stdout_path.open("xb")
        try:
            err = stderr_path.open("xb")
        except BaseException:
            out.close()
            raise
        started_at = self.clock.utc_now()
        started_mono = self.clock.monotonic()
        try:
            proc = subprocess.Popen(
                request.argv, cwd=request.cwd, env=request.environment or None,
                stdin=subprocess.PIPE if request.stdin is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, shell=False, bufsize=0,
            )
        except BaseException:
            out.close()
            err.close()
            raise
        handle = LocalProcess(request, proc, started_mono, started_at, out, err, self._events,
                              self.preview_bytes, None, self.observer_callback)
        for name, pipe, target in (("stdout", proc.stdout, out), ("stderr", proc.stderr, err)):
            thread = threading.Thread(target=self._drain, args=(handle, name, pipe, target), daemon=True)
            handle.threads.append(thread)
            thread.start()
        try:
            observer_record = self._observer_record(request, proc.pid, stdout_path=stdout_path,
                proc_root=self.proc_root, finalization_grace_seconds=self.finalization_grace_seconds,
                started_at=started_at, started_monotonic=started_mono) if self.observer_callback else None
        except BaseException as start_error:
            try:
                self.stop(handle, started_mono + request.timeout_seconds)
            except BaseException as cleanup_error:
                raise RuntimeError("observer process identity failed and bounded process cleanup failed") from cleanup_error
            raise start_error
        handle.observer_record = observer_record
        if observer_record is not None:
            try:
                self.observer_callback({"event": "started", **observer_record})
            except BaseException as start_error:
                try:
                    self.stop(handle, started_mono + request.timeout_seconds)
                except BaseException as cleanup_error:
                    raise RuntimeError("observer publication failed and bounded process cleanup failed") from cleanup_error
                raise start_error
        if request.stdin is not None and proc.stdin is not None:
            try:
                proc.stdin.write(request.stdin.encode())
                proc.stdin.close()
            except OSError:
                pass
        waiter = threading.Thread(target=self._watch_exit, args=(handle,), daemon=True)
        handle.threads.append(waiter)
        waiter.start()
        return handle

    def _watch_exit(self, handle: LocalProcess) -> None:
        handle.process.wait()
        if handle.observer_record is not None and handle.observer_callback is not None:
            try:
                handle.observer_callback({"event": "completed", "exit_code": handle.process.returncode,
                    "finished_at": self.clock.utc_now().astimezone(timezone.utc).isoformat(),
                    "finished_monotonic": self.clock.monotonic(), **handle.observer_record})
            except BaseException as exc:
                handle.observer_errors.append(f"observer progress update failed: {type(exc).__name__}")
        event = ProcessEvent(handle, "exit", "", self.clock.monotonic(), self.clock.utc_now())
        while True:
            try:
                handle.events.put(event, timeout=0.1)
                return
            except queue.Full:
                # The event is only a wake-up; process state is available from poll().
                return

    @staticmethod
    def _observer_record(request: CommandRequest, pid: int, *, stdout_path: Path,
                         proc_root: Path = Path("/proc"), started_at: datetime,
                         started_monotonic: float,
                         finalization_grace_seconds: float | None = None) -> Mapping[str, object] | None:
        """Capture actual client processes and the paths already owned by F03."""
        if not request.argv:
            return None
        tool = Path(request.argv[0]).name
        if tool == "sockperf":
            kind = "producer"
        elif tool == "iperf3" and "-c" in request.argv:
            kind = "tcp_client"
        else:
            return None
        try:
            if kind == "producer":
                index = request.argv.index("--full-log")
                output = Path(request.argv[index + 1])
            else:
                output = Path(stdout_path)
            workspace = Path(request.cwd).resolve(strict=True)
            output = output.resolve(strict=False)
            relative = output.relative_to(workspace).as_posix()
            stat = proc_root / str(pid) / "stat"
            stat = stat.read_text(encoding="ascii")
            fields = stat[stat.rfind(")") + 2:].split()
            ticks = int(fields[19])
            boot_id = (proc_root / "sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
        except (OSError, ValueError, IndexError, TypeError) as exc:
            raise RuntimeError("actual Sockperf observer process identity/path is unavailable") from exc
        if not relative or relative.startswith("../") or ticks <= 0 or len(boot_id) != 36:
            raise RuntimeError("actual Sockperf observer process identity/path is invalid")
        action_id = request.action_id
        prefix = "sockperf-" if kind == "producer" else "iperf3-"
        if not action_id.startswith(prefix) or len(action_id) == len(prefix):
            raise RuntimeError("actual measurement observer action identity is invalid")
        try:
            duration = int(request.argv[request.argv.index("-t") + 1])
        except (ValueError, IndexError, TypeError):
            raise RuntimeError("actual measurement observer duration is unavailable") from None
        if (isinstance(finalization_grace_seconds, bool)
                or not isinstance(finalization_grace_seconds, (int, float))
                or not math.isfinite(finalization_grace_seconds) or finalization_grace_seconds <= 0):
            raise RuntimeError("actual measurement observer finalization grace is unavailable")
        return {"kind": kind, "pid": pid, "boot_id": boot_id, "start_ticks": ticks,
                "path": relative, "action_id": action_id, "unit_id": action_id[len(prefix):],
                "argv": list(request.argv), "started_at": started_at.astimezone(timezone.utc).isoformat(),
                "started_monotonic": started_monotonic,
                "timeout_seconds": request.timeout_seconds, "requested_seconds": duration,
                "finalization_grace_seconds": float(finalization_grace_seconds),
                "streaming_output": kind == "tcp_client" and "--json-stream" in request.argv
                    and "--forceflush" in request.argv}

    def _drain(self, handle: LocalProcess, channel: str, pipe: object, target: BinaryIO) -> None:
        try:
            while True:
                chunk = pipe.read(4096)  # type: ignore[attr-defined]
                if not chunk:
                    break
                target.write(chunk)
                target.flush()
                preview = handle.preview[channel]
                if len(preview) < handle.preview_limit:
                    preview.extend(chunk[:handle.preview_limit - len(preview)])
                event = ProcessEvent(handle, channel, chunk.decode("utf-8", errors="replace"), self.clock.monotonic(), self.clock.utc_now())
                while True:
                    try:
                        handle.events.put(event, timeout=0.1)
                        break
                    except queue.Full:
                        if handle.process.poll() is not None:
                            # Keep the durable file complete; event pressure must not block reaping.
                            break
        except (OSError, ValueError) as exc:
            handle.stream_errors.append(f"{channel} stream write/read failed: {type(exc).__name__}: {exc}")
        finally:
            try:
                pipe.close()  # type: ignore[attr-defined]
            except (OSError, ValueError) as exc:
                handle.stream_errors.append(f"{channel} pipe close failed: {type(exc).__name__}: {exc}")
            try:
                target.flush()
            except (OSError, ValueError) as exc:
                handle.stream_errors.append(f"{channel} output flush failed: {type(exc).__name__}: {exc}")

    def next_event(self, handles: Sequence[object], deadline_monotonic: float) -> Optional[ProcessEvent]:
        del handles  # events are tagged by their owning handle
        timeout = deadline_monotonic - self.clock.monotonic()
        if timeout <= 0:
            return None
        try:
            # A child exit event is queued before its watcher thread returns.
            # If poll() sees that thread still alive, the next poll must not
            # sleep through the entire guest deadline with no further event.
            return self._events.get(timeout=min(timeout, _EVENT_RECHECK_SECONDS))
        except queue.Empty:
            return None

    def poll(self, handle: object) -> Optional[CommandResult]:
        item = self._as_local(handle)
        if item.result is not None:
            return item.result
        code = item.process.poll()
        if code is None or any(thread.is_alive() for thread in item.threads):
            return None
        return self._finish(item, CommandOutcome.SUCCEEDED if code == 0 else CommandOutcome.FAILED, code)

    def stop(self, handle: object, deadline_monotonic: float) -> CommandResult:
        item = self._as_local(handle)
        if item.result is not None:
            return item.result
        proc = item.process
        shutdown_errors: list[str] = []
        try:
            if proc.poll() is None:
                try:
                    proc.terminate()
                except BaseException as exc:
                    shutdown_errors.append(f"terminate failed: {type(exc).__name__}: {exc}")
            # Keep explicit portions of the original command window for SIGKILL,
            # reap, and draining. A stopped or TERM-resistant process must not
            # consume the entire window before escalation can run.
            available = max(0.0, deadline_monotonic - self.clock.monotonic())
            term_budget = available / 3.0
            try:
                proc.wait(timeout=term_budget)
            except subprocess.TimeoutExpired:
                pass
            except BaseException as exc:
                shutdown_errors.append(f"wait failed: {type(exc).__name__}: {exc}")
            kill_attempted = proc.poll() is None
            if kill_attempted:
                try:
                    proc.kill()
                except BaseException as exc:
                    shutdown_errors.append(f"kill failed: {type(exc).__name__}: {exc}")
            if kill_attempted:
                reap_budget = max(0.0, deadline_monotonic - self.clock.monotonic()) / 2.0
                try:
                    proc.wait(timeout=reap_budget)
                except subprocess.TimeoutExpired as exc:
                    shutdown_errors.append(f"reap failed: {type(exc).__name__}: {exc}")
                except BaseException as exc:
                    shutdown_errors.append(f"reap failed: {type(exc).__name__}: {exc}")
        finally:
            for thread in item.threads:
                try:
                    thread.join(timeout=max(0.0, deadline_monotonic - self.clock.monotonic()))
                except BaseException as exc:
                    shutdown_errors.append(f"drain join failed: {type(exc).__name__}: {exc}")
            item.stream_errors.extend(shutdown_errors)
            # Every bounded shutdown path owns these streams. Drain workers have
            # already had their remaining deadline to flush and close their pipes.
            for name, stream in (("stdout", item.stdout_file), ("stderr", item.stderr_file)):
                if not getattr(stream, "closed", False):
                    try:
                        stream.flush()
                    except BaseException as exc:
                        item.stream_errors.append(f"{name} stream flush failed: {type(exc).__name__}: {exc}")
                    try:
                        stream.close()
                    except BaseException as exc:
                        item.stream_errors.append(f"{name} stream close failed: {type(exc).__name__}: {exc}")
        if proc.poll() is None or any(thread.is_alive() for thread in item.threads):
            details = "; ".join(dict.fromkeys(item.stream_errors))
            error = "measurement process could not be reaped before deadline"
            raise TimeoutError(f"{error}: {details}" if details else error)
        return self._finish(item, CommandOutcome.INTERRUPTED, None)

    def _finish(self, item: LocalProcess, outcome: CommandOutcome, code: Optional[int]) -> CommandResult:
        if item.result is not None:
            return item.result
        # Normal completion owns the same files as stop(). A broken close on one
        # stream must not skip the other stream or escape poll(), since callers
        # use that result to enter their bounded cleanup/failure path.
        for name, stream in (("stdout", item.stdout_file), ("stderr", item.stderr_file)):
            if getattr(stream, "closed", False):
                continue
            try:
                stream.flush()
            except BaseException as exc:
                item.stream_errors.append(f"{name} stream flush failed: {type(exc).__name__}: {exc}")
            if not getattr(stream, "closed", False):
                try:
                    stream.close()
                except BaseException as exc:
                    item.stream_errors.append(f"{name} stream close failed: {type(exc).__name__}: {exc}")
            # A close implementation may fail transiently. Retry once, without
            # looping, while preserving an explicit unresolved state if it fails.
            if not getattr(stream, "closed", False):
                try:
                    stream.close()
                except BaseException as exc:
                    item.stream_errors.append(f"{name} stream close retry failed: {type(exc).__name__}: {exc}")
                if not getattr(stream, "closed", False):
                    item.stream_errors.append(f"{name} stream remains open after finalization")
        finished_at = self.clock.utc_now()
        finished_monotonic = self.clock.monotonic()
        duration = finished_monotonic - item.started_monotonic
        utc_elapsed = (finished_at - item.started_at).total_seconds()
        stdout = bytes(item.preview["stdout"]).decode("utf-8", errors="replace")
        stderr = bytes(item.preview["stderr"]).decode("utf-8", errors="replace")
        item.finished_at = finished_at
        item.finished_monotonic = finished_monotonic
        errors = [*item.stream_errors, *item.observer_errors]
        if errors:
            stderr = (stderr + "\n" + "\n".join(errors))[-self.preview_bytes:]
            if outcome != CommandOutcome.FAILED:
                outcome, code = CommandOutcome.FAILED, 125
        for secret in sorted((s for s in item.request.redactions if s), key=len, reverse=True):
            stdout = stdout.replace(secret, "[REDACTED]")
            stderr = stderr.replace(secret, "[REDACTED]")
        item.result = CommandResult(
            action_id=item.request.action_id, outcome=outcome, started_at=item.started_at,
            finished_at=finished_at, duration_seconds=duration, duration_basis="monotonic",
            monotonic_started=item.started_monotonic, monotonic_finished=finished_monotonic,
            utc_elapsed_discrepancy_seconds=utc_elapsed - duration, exit_code=code,
            stdout=stdout, stderr=stderr, redactions=item.request.redactions,
        )
        return item.result

    @staticmethod
    def _as_local(handle: object) -> LocalProcess:
        if not isinstance(handle, LocalProcess):
            raise TypeError("handle was not created by LocalMeasurementProcesses")
        return handle
