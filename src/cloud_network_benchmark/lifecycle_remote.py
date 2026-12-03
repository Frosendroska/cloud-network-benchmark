"""Source-bound provider remote-stage composition for F09."""
from __future__ import annotations

import subprocess
import shlex
import hashlib
import json
import re
import time
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Mapping


def _wait_for_stabilization(*, wait_until: float, deadline: Any,
        clock: Callable[[], float], cancelled: Callable[[], bool],
        sleep: Callable[[float], None]) -> None:
    """Use one monotonic sample to bound each stabilization sleep."""
    while True:
        if cancelled():
            raise InterruptedError("controller cancellation was requested during stabilization")
        now = clock()
        if deadline.remaining(lambda: now) <= 0:
            raise TimeoutError("original provider cap expired during stabilization/slot wait")
        remaining = wait_until - now
        if remaining <= 0:
            return
        sleep(min(1.0, remaining))


@dataclass
class _Attempt:
    deployment: Any
    connection: Any
    deadline: Any
    child: Any
    observation: Any
    result_root: Path
    source_revision: str
    initialization_revision: str | None = None
    prepared: Any = None
    stable: Any = None
    diagnostics: dict[str, Any] | None = None
    guest: Any = None
    measurement_ended_at: datetime | None = None
    closures: dict[str, Any] | None = None
    listener_closure: Any = None
    inventories: dict[str, Any] | None = None
    manifest: Any = None
    retrieval: Any = None
    f03_process_record: dict[str, Any] | None = None
    f03_process_absent_at: datetime | None = None


def _parse_day_guest_free_bytes(result: Any, *, minimum_free_bytes: int) -> int:
    """Parse one command-bound GNU df sample and enforce the immutable DAY27 floor."""
    from .contracts.common import CommandOutcome
    if (result.outcome != CommandOutcome.SUCCEEDED or result.exit_code != 0
            or not isinstance(result.stdout, str)):
        raise ValueError("guest free-space command did not succeed")
    lines = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    if len(lines) != 2 or lines[0] != "Avail" or not re.fullmatch(r"[0-9]+", lines[1]):
        raise ValueError("guest free-space command result is malformed")
    available = int(lines[1])
    if available < minimum_free_bytes:
        raise ValueError("guest free space is below the bound DAY27 raw/archive/staging floor")
    return available


def _latest_common_measurement_start(cap_expires_at: datetime, allowance: Any, provider: str) -> datetime:
    """Latest UTC start preserving this participant's immutable STOP/cap and full close budget."""
    if cap_expires_at.tzinfo is None or cap_expires_at.utcoffset() is None:
        raise ValueError("original cap expiry must be timezone-aware")
    if provider not in allowance.provider_leads_seconds:
        raise ValueError("provider is outside the frozen ready-trigger allowance")
    required = (float(allowance.measurement_seconds)
        + float(allowance.measurement_shutdown_seconds)
        + float(allowance.retrieval_seconds)
        + float(allowance.cleanup_seconds)
        + float(allowance.provider_leads_seconds[provider]))
    return (cap_expires_at.astimezone(timezone.utc) - timedelta(seconds=required))


def _measurement_failure_outcome(exc: BaseException) -> Any:
    """Retain bounded-path adapter actions with the failed handoff outcome."""
    from .orchestration import ProviderStageOutcome
    evidence = {"failure": f"{type(exc).__name__}: remote measurement handoff failed ({exc})"}
    actions = getattr(exc, "remote_actions", ())
    if actions:
        evidence["actions"] = actions
    return ProviderStageOutcome("measure", False, evidence)


def _prepared_barrier_entry_id(observation: Any, runtime: Mapping[str, Any]) -> str:
    """Resolve the exact prepared entry identity for a frozen barrier participant."""
    schedule_entry = getattr(observation, "schedule_entry", None)
    schedule_entry = getattr(schedule_entry, "value", None)
    schedule_id = getattr(schedule_entry, "entry_id", None)
    observer = runtime.get("observer")
    observer_id = observer.get("entry_id") if isinstance(observer, Mapping) else None
    if schedule_id is not None and observer_id is not None and schedule_id != observer_id:
        raise ValueError("prepared schedule and observer entry identities differ")
    entry_id = schedule_id or observer_id
    if not isinstance(entry_id, str) or not entry_id.strip():
        raise ValueError("prepared barrier requires exact schedule or runtime observer entry identity")
    return entry_id


def _exact_barrier_participant(participants: list[Mapping[str, Any]], *,
        entry_id: str, provider: str, run_id: str) -> Mapping[str, Any]:
    matches = [row for row in participants if row.get("entry_id") == entry_id
        and row.get("provider") == provider and row.get("run_id") == run_id]
    if len(matches) != 1:
        raise ValueError("prepared barrier does not contain exactly one matching child")
    return matches[0]


def _generated_archive_entry_id(observation: Any, run_id: str) -> str:
    """Match generated archive barriers, which retain the legacy schedule/run key."""
    schedule_entry = getattr(observation, "schedule_entry", None)
    schedule_entry = getattr(schedule_entry, "value", None)
    return getattr(schedule_entry, "entry_id", None) or run_id


def _fetch_bounded_guest_archive_part(*, runner: Any, connection: Any, role: str,
        source_path: str, destination: Path, staging_directory: Path, size_bytes: int,
        maximum_staging_bytes: int, minimum_free_bytes: int,
        controller_quota_free_bytes: int, deadline: Any, clock: Callable[[], float],
        action_id: str, actions: list[Any]) -> Path:
    """Receive one frozen guest part through the bounded SSH stdout path."""
    from pathlib import PurePosixPath
    from .access import _action, _request
    from .contracts.common import CommandOutcome
    from .retrieval import _bounded_stream_script

    source = PurePosixPath(source_path)
    if (not source_path.startswith("/") or source.as_posix() != source_path
            or ".." in source.parts):
        raise ValueError("guest archive part source must be normalized absolute POSIX")
    if (type(size_bytes) is not int or size_bytes <= 0
            or type(maximum_staging_bytes) is not int or maximum_staging_bytes <= 0
            or type(minimum_free_bytes) is not int or minimum_free_bytes < 0
            or type(controller_quota_free_bytes) is not int or controller_quota_free_bytes < 0):
        raise ValueError("guest archive receive bounds must be positive measured integers")
    if size_bytes > maximum_staging_bytes or size_bytes + minimum_free_bytes > controller_quota_free_bytes:
        raise OSError("one bounded guest part does not fit the configured staging quota")
    staging_directory, destination = Path(staging_directory), Path(destination)
    if (staging_directory.is_symlink() or not staging_directory.is_dir()
            or destination.parent.resolve() != staging_directory.resolve()
            or destination.exists() or destination.is_symlink()):
        raise ValueError("bounded guest part destination is not a new one-part staging file")
    remaining = deadline.remaining(clock, cleanup=True)
    if remaining <= 0:
        raise TimeoutError("guest archive part reached the original retrieval window")
    vm = connection.vm_a if role == "vm_a" else connection.vm_b if role == "vm_b" else None
    if vm is None:
        raise ValueError("guest archive part role must be vm_a or vm_b")
    request = _request(action_id, vm,
        ["sh", "-c", _bounded_stream_script(source_path, size_bytes)],
        min(connection.timeouts.transfer_seconds, remaining))
    request = request.model_copy(update={"argv": [request.argv[0], "-T", *request.argv[1:]]})
    from .contracts.execution import CommandResult
    started = datetime.now(timezone.utc)
    try:
        result = runner.run_bounded_copy(request, destination, size_bytes)
    except KeyboardInterrupt:
        finished = datetime.now(timezone.utc)
        result = CommandResult(action_id=action_id, outcome=CommandOutcome.INTERRUPTED,
            started_at=started, finished_at=finished,
            duration_seconds=max(0.0, (finished - started).total_seconds()),
            exit_code=None, stdout="", stderr="bounded guest archive receive interrupted",
            redactions=request.redactions)
    except Exception as exc:
        finished = datetime.now(timezone.utc)
        result = CommandResult(action_id=action_id, outcome=CommandOutcome.FAILED,
            started_at=started, finished_at=finished,
            duration_seconds=max(0.0, (finished - started).total_seconds()),
            exit_code=1, stdout="", stderr=f"bounded guest archive receiver raised {type(exc).__name__}",
            redactions=request.redactions)
    actions.append(_action(request.action_id, request.action_type, vm, request, result))
    if result.outcome != CommandOutcome.SUCCEEDED:
        destination.unlink(missing_ok=True)
        raise RuntimeError(f"one bounded archive part retrieval failed for {role}")
    if destination.is_symlink() or not destination.is_file() or destination.stat().st_size != size_bytes:
        destination.unlink(missing_ok=True)
        raise ValueError("retrieved guest part differs from its frozen byte bound")
    return destination


def acquire_day_checkpoint_sources(*, identity: Mapping[str, Any], progress: Mapping[str, Any],
        deadline: Any, context: Mapping[str, Any], offsets: Mapping[str, int],
        prefix_hashes: Mapping[str, str], maximum_source_bytes: int,
        maximum_checkpoint_bytes: int, maximum_transfer_seconds: float) -> Mapping[str, Any]:
    """Acquire only closed RTT chunks and sealed VM-B/client/clock JSONL prefixes."""
    import tempfile
    from uuid import uuid4
    from pathlib import PurePosixPath
    from .access import _action, _execute, _request
    from .contracts.common import CommandOutcome
    from .retrieval import _bounded_stream_script, _inventory_script

    connection = context["connection"]
    bootstrap = context["bootstrap"]
    runner = context["runner"]
    clock = context["clock"]
    workspace = PurePosixPath(context["workspace"])
    if (not workspace.is_absolute() or ".." in workspace.parts
            or workspace.as_posix() != str(workspace)):
        raise ValueError("checkpoint workspace must be a normalized absolute guest path")
    files: dict[str, bytes] = {}
    source_offsets: dict[str, int] = {}
    source_prefix_sha256: dict[str, str] = {}
    provenance: list[dict[str, Any]] = []
    transfer_used = 0
    source_read_used = 0
    actions = []
    started = clock.monotonic()
    attempts = 0

    def remaining() -> float:
        value = min(deadline.remaining(clock.monotonic, cleanup=True),
            maximum_transfer_seconds - (clock.monotonic() - started))
        if value <= 0:
            raise TimeoutError("DAY checkpoint exhausted transfer or original cleanup allowance")
        return value

    def remote_copy(role: str, source_path: str, destination: Path, maximum_bytes: int) -> tuple[bytes, str]:
        nonlocal transfer_used, source_read_used, attempts
        attempts += 1
        vm = connection.vm_a if role == "vm_a" else connection.vm_b
        observe = _request(f"day-checkpoint-observe-{attempts}-{role}", vm,
            ["sh", "-c", _inventory_script(source_path)],
            min(connection.timeouts.command_seconds, remaining()))
        result = _execute(runner, observe)
        actions.append(_action(observe.action_id, observe.action_type, vm, observe, result))
        if result.outcome != CommandOutcome.SUCCEEDED:
            raise RuntimeError("checkpoint source observation failed")
        fields = result.stdout.split()
        if len(fields) != 2 or not fields[0].isdigit() or len(fields[1]) != 64:
            raise ValueError("checkpoint source observation is malformed")
        size, expected_digest = int(fields[0]), fields[1]
        if size <= 0 or size > maximum_bytes or transfer_used + size > maximum_checkpoint_bytes:
            raise ValueError("checkpoint copy exceeds configured byte limits")
        request = _request(f"day-checkpoint-copy-{attempts}-{role}", vm,
            ["sh", "-c", _bounded_stream_script(source_path, size)],
            min(connection.timeouts.transfer_seconds, remaining()))
        request = request.model_copy(update={"argv": [request.argv[0], "-T", *request.argv[1:]]})
        result = runner.run_bounded_copy(request, destination, size)
        actions.append(_action(request.action_id, request.action_type, vm, request, result))
        if result.outcome != CommandOutcome.SUCCEEDED or not destination.is_file():
            raise RuntimeError("checkpoint bounded copy failed")
        data = destination.read_bytes()
        import hashlib
        if len(data) != size or hashlib.sha256(data).hexdigest() != expected_digest:
            raise ValueError("checkpoint destination differs from observed source bytes")
        transfer_used += size
        source_read_used += 2 * size
        if source_read_used > maximum_source_bytes:
            raise ValueError("checkpoint guest source I/O exceeded its configured byte bound")
        return data, expected_digest

    def snapshot_jsonl(role: str, source_path: str, key: str, *, first_record: bool = False,
                       validate_jsonl: bool = True):
        nonlocal source_read_used, attempts
        attempts += 1
        vm = connection.vm_a if role == "vm_a" else connection.vm_b
        prior_offset = 0 if first_record else offsets.get(key, 0)
        prior_hash = None if first_record else prefix_hashes.get(key)
        source_read_limit = maximum_source_bytes - source_read_used
        if source_read_limit <= 0:
            raise ValueError("checkpoint exhausted its configured source-read byte budget")
        snapshot_dir = str(workspace / ".cnb-day-checkpoint-tmp")
        snapshot_name = f"snapshot-{uuid4().hex}.jsonl"
        snapshot_path = str(PurePosixPath(snapshot_dir) / snapshot_name)
        script = r"""import hashlib,json,os,re,stat,sys,uuid
src,tmpdir,offset,prior,maxsrc,maxdelta,first,jsonl=sys.argv[1:]
offset,maxsrc,maxdelta=int(offset),int(maxsrc),int(maxdelta)
first=first=='1'
jsonl=jsonl=='1'
fd=os.open(src,os.O_RDONLY|getattr(os,'O_NOFOLLOW',0))
st=os.fstat(fd)
assert stat.S_ISREG(st.st_mode)
if first:
    data=os.read(fd,min(maxsrc,1048577))
    end=data.find(b'\n')+1
    assert end>0 and end<=1048576
    raw=data[:end]
    delta=raw
    read_bytes=end
else:
    assert st.st_size<=maxsrc
    data=bytearray()
    while True:
        block=os.read(fd,65536)
        if not block: break
        data.extend(block)
        if len(data)>maxsrc: raise ValueError('source byte bound')
    raw=bytes(data)
    assert offset<=len(raw)
    if offset: assert hashlib.sha256(raw[:offset]).hexdigest()==prior
    end=raw.rfind(b'\n')+1
    if end==offset:
        print(json.dumps({'empty':True,'source_read_bytes':len(raw)}))
        sys.exit(0)
    delta=raw[offset:end]
    read_bytes=len(raw)
assert len(delta)<=maxdelta
if jsonl:
    rows=[json.loads(line,parse_constant=lambda x: (_ for _ in ()).throw(ValueError(x)))
          for line in delta.splitlines() if line]
    assert all(isinstance(row,dict) for row in rows)
else:
    delta.decode('utf-8')
assert not first or rows[0].get('event')=='start'
os.makedirs(tmpdir,mode=0o700,exist_ok=True)
assert not os.path.islink(tmpdir) and stat.S_ISDIR(os.lstat(tmpdir).st_mode)
for name in os.listdir(tmpdir):
    if not re.fullmatch(r'[0-9a-f]{32}\.jsonl',name):
        raise ValueError('unexpected checkpoint staging entry')
    stale=os.path.join(tmpdir,name)
    stale_stat=os.lstat(stale)
    if not stat.S_ISREG(stale_stat.st_mode) or stale_stat.st_size>maxdelta:
        raise ValueError('unsafe or oversized checkpoint staging entry')
    os.unlink(stale)
out=os.path.join(tmpdir,uuid.uuid4().hex+'.jsonl')
fdout=os.open(out,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
try:
    written=0
    while written<len(delta):
        count=os.write(fdout,delta[written:])
        if count<=0: raise OSError("short checkpoint snapshot write")
        written+=count
    os.fsync(fdout)
finally:
    os.close(fdout)
prefix=raw[:end]
print(json.dumps({'empty':False,'path':out,'size':len(delta),
 'sha256':hashlib.sha256(delta).hexdigest(),'offset':end,
 'prefix_sha256':hashlib.sha256(prefix).hexdigest(),
 'source_read_bytes':read_bytes},separators=(',',':')))"""
        import base64
        encoded_script = base64.b64encode(script.encode("utf-8")).decode("ascii")
        safe_python = f"import base64;exec(base64.b64decode('{encoded_script}'))"
        request = _request(f"day-checkpoint-snapshot-{attempts}-{role}-{key}", vm,
            ["python3", "-c", safe_python, source_path, snapshot_dir, str(prior_offset),
             prior_hash or "", str(source_read_limit), str(maximum_checkpoint_bytes),
             "1" if first_record else "0", "1" if validate_jsonl else "0"],
            min(connection.timeouts.command_seconds, remaining()))
        result = _execute(runner, request)
        actions.append(_action(request.action_id, request.action_type, vm, request, result))
        if result.outcome != CommandOutcome.SUCCEEDED:
            raise RuntimeError("checkpoint source prefix could not be sealed")
        metadata = json.loads(result.stdout.strip().splitlines()[-1])
        if metadata.get("empty") is True:
            source_read_used += metadata.get("source_read_bytes", 0)
            if source_read_used > maximum_source_bytes:
                raise ValueError("checkpoint guest source I/O exceeded its configured byte bound")
            return
        if (set(metadata) != {"empty", "path", "size", "sha256", "offset", "prefix_sha256", "source_read_bytes"}
                or not isinstance(metadata["path"], str)
                or PurePosixPath(metadata["path"]).parent.as_posix() != snapshot_dir
                or not re.fullmatch(r"[0-9a-f]{32}\.jsonl", PurePosixPath(metadata["path"]).name)
                or type(metadata["size"]) is not int or metadata["size"] <= 0
                or metadata["size"] > maximum_checkpoint_bytes
                or not isinstance(metadata["sha256"], str)
                or len(metadata["sha256"]) != 64
                or any(char not in "0123456789abcdef" for char in metadata["sha256"])
                or type(metadata["offset"]) is not int or metadata["offset"] <= 0
                or type(metadata["source_read_bytes"]) is not int
                or metadata["source_read_bytes"] > source_read_limit):
            raise ValueError("checkpoint source prefix receipt is malformed")
        def remove_staged_snapshot(*, required: bool):
            cleanup = _request(f"day-checkpoint-snapshot-clean-{attempts}-{role}-{key}", vm,
                ["rm", "-f", "--", metadata["path"]],
                min(connection.timeouts.command_seconds, remaining()))
            cleanup_result = _execute(runner, cleanup)
            actions.append(_action(cleanup.action_id, cleanup.action_type, vm, cleanup, cleanup_result))
            if required and cleanup_result.outcome != CommandOutcome.SUCCEEDED:
                raise RuntimeError("checkpoint guest snapshot cleanup failed")
            return cleanup
        try:
            with tempfile.TemporaryDirectory(prefix="cnb-day-checkpoint-") as temp_dir:
                target = Path(temp_dir) / "snapshot.jsonl"
                data, digest = remote_copy(role, metadata["path"], target, metadata["size"])
            if len(data) != metadata["size"] or digest != metadata["sha256"]:
                raise ValueError("checkpoint staged snapshot differs from its sealed size or digest")
        except BaseException:
            remove_staged_snapshot(required=False)
            raise
        cleanup = remove_staged_snapshot(required=True)
        source_read_used += metadata["source_read_bytes"]
        if source_read_used > maximum_source_bytes:
            raise ValueError("checkpoint guest source I/O exceeded its configured byte bound")
        files[key] = data
        source_offsets[key] = metadata["offset"]
        source_prefix_sha256[key] = metadata["prefix_sha256"]
        provenance.append({"kind": "source_snapshot", "role": role, "path": source_path,
            "source_offset": metadata["offset"], "source_prefix_sha256": metadata["prefix_sha256"],
            "snapshot_sha256": digest, "source_read_bytes": metadata["source_read_bytes"],
            "action_ids": [request.action_id, cleanup.action_id]})

    try:
        with tempfile.TemporaryDirectory(prefix="cnb-day-checkpoint-") as temp_dir:
            closed_chunks = [row for row in progress.get("sockperf_chunks", [])
                if row.get("state") == "completed" and row.get("output_state") == "complete"
                and row.get("unit_id") and row.get("path")]
            journal = {row["action_id"]: row for row in progress.get("command_journal", [])
                if isinstance(row, Mapping) and row.get("action_id")}
            for row in closed_chunks:
                key = f"vm_a/{row['path']}"
                if key in offsets:
                    continue
                command = journal.get(f"sockperf-{row['unit_id']}")
                if command is None or command.get("state") != "succeeded" or command.get("path") != row["path"]:
                    continue
                source_path = str(workspace / row["path"])
                target = Path(temp_dir) / f"chunk-{len(files):04d}.csv"
                action_start = len(actions)
                data, digest = remote_copy("vm_a", source_path, target,
                    maximum_source_bytes)
                files[key] = data; source_offsets[key] = len(data); source_prefix_sha256[key] = digest
                provenance.append({"kind": "command", "record": dict(command)})
                provenance.append({"kind": "source_snapshot", "role": "vm_a",
                    "path": source_path, "source_offset": len(data),
                    "source_prefix_sha256": digest,
                    "action_ids": [item.action_id for item in actions[action_start:]]})
                observation_relative = f"measurements/day/probes/{row['unit_id']}.acquisition.stderr"
                observation_path = str(workspace / observation_relative)
                observation_key = f"vm_a/{observation_relative}"
                if observation_key not in offsets:
                    snapshot_jsonl("vm_a", observation_path, observation_key, validate_jsonl=False)
            client = progress.get("tcp_client")
            if isinstance(client, Mapping) and client.get("path") and f"vm_a/{client['path']}" not in offsets:
                snapshot_jsonl("vm_a", str(workspace / client["path"]),
                    f"vm_a/{client['path']}", first_record=True)
                client_command = journal.get(client.get("action_id"))
                if client_command is None:
                    raise ValueError("DAY client start lacks its observed command journal")
                provenance.append({"kind": "command", "record": dict(client_command)})
            client_observation = "measurements/day/iperf3-acquisition.stderr"
            client_observation_key = f"vm_a/{client_observation}"
            if client_observation_key not in offsets:
                snapshot_jsonl("vm_a", str(workspace / client_observation),
                    client_observation_key, validate_jsonl=False)
            listener = next((row for row in bootstrap.listeners
                if getattr(row, "tool", None) == "iperf3"), None)
            if listener is None or not getattr(listener, "stdout_path", None):
                raise ValueError("DAY receiver source path is unavailable")
            receiver_path = PurePosixPath(listener.stdout_path)
            receiver_relative = receiver_path.relative_to(workspace).as_posix()
            snapshot_jsonl("vm_b", str(receiver_path), f"vm_b/{receiver_relative}")
            receiver_observation = str(PurePosixPath(listener.stderr_path))
            try:
                receiver_observation_relative = PurePosixPath(receiver_observation).relative_to(workspace).as_posix()
            except ValueError as exc:
                raise ValueError("DAY receiver observation path is outside the workspace") from exc
            snapshot_jsonl("vm_b", receiver_observation,
                f"vm_b/{receiver_observation_relative}", validate_jsonl=False)
            client_prefix = files.get(f"vm_a/{client['path']}") if isinstance(client, Mapping) and client.get("path") else None
            receiver_key = f"vm_b/{receiver_relative}"
            receiver_prefix = files.get(receiver_key)
            if client_prefix is not None and receiver_prefix is not None:
                from .acquisition import _native_start
                client_rows = [json.loads(line) for line in client_prefix.splitlines() if line]
                receiver_rows = [json.loads(line) for line in receiver_prefix.splitlines() if line]
                if not client_rows or not receiver_rows:
                    raise ValueError("DAY checkpoint lacks native client and receiver start records")
                client_start = _native_start(client_rows[0])
                matching = [_native_start(row) for row in receiver_rows
                    if row.get("event") == "start"]
                client_cookie = client_start.get("cookie") if client_start is not None else None
                if (not isinstance(client_cookie, str) or not client_cookie
                        or not any(row is not None and row.get("cookie") == client_cookie
                            for row in matching)):
                    raise ValueError("DAY client and receiver prefixes do not bind one native iperf session")
            for role in ("vm_a", "vm_b"):
                path = str(workspace / f"diagnostics/{role}-clock.jsonl")
                key = f"{role}/diagnostics/{role}-clock.jsonl"
                snapshot_jsonl(role, path, key)
            provenance.extend({"kind": "command", "record": dict(row)}
                for row in progress.get("command_journal", [])
                if row.get("unit_id") == "diagnostic-day" and row.get("action_id") not in
                    {item.get("record", {}).get("action_id") for item in provenance})
            listener_action = next((action for action in bootstrap.actions
                if action.action_id == "f02r-vm_b-listener-iperf3"), None)
            if listener_action is not None:
                provenance.append({"kind": "command", "record": listener_action.model_dump(mode="json")})
    except Exception:
        raise
    if not files:
        return {"files": {}, "source_offsets": {}, "source_prefix_sha256": {},
            "command_provenance": [], "source_read_bytes": source_read_used,
            "transfer_bytes": transfer_used, "actions": actions}
    provenance.extend({"kind": "transport_action", "record": action.model_dump(mode="json")}
        for action in actions)
    return {"files": files, "source_offsets": source_offsets,
        "source_prefix_sha256": source_prefix_sha256, "command_provenance": provenance,
        "source_read_bytes": source_read_used, "transfer_bytes": transfer_used, "actions": actions}


def _expected_checkout_revision(initialized_revision: str, transition_plan: Mapping[str, Any] | None) -> str:
    """Use the approved future commit only for a valid same-case transition."""
    if transition_plan is None:
        return initialized_revision
    replacement = transition_plan.get("replacement", {})
    value = replacement.get("implementation_commit")
    if not isinstance(value, str) or len(value) not in {40, 64}:
        raise ValueError("transition plan has no exact future checkout revision")
    return value


def _week_full_authority_admits_archive(*, reference: Mapping[str, Any], provider: str,
        child: Any, repository_root: Path) -> bool:
    """Check full WEEK authority, child identity and current source before local archive."""
    path = Path(str(reference.get("path", "")))
    if (not path.is_absolute() or path.is_symlink() or not path.is_file()
            or hashlib.sha256(path.read_bytes()).hexdigest() != reference.get("sha256")):
        raise ValueError("WEEK archival authority is missing or changed")
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("WEEK archival authority is unreadable") from exc
    from .week_plan_authority import AUTHORITY_TYPE, current_implementation_source_sha256
    if (document.get("authority_type") != AUTHORITY_TYPE
            or document.get("approval_status") != "approved"
            or document.get("stage_id") != reference.get("stage_id")
            or document.get("campaign_scope_sha256") != reference.get("campaign_scope_sha256")):
        raise ValueError("WEEK archival authority is not the exact approved full-campaign scope")
    source = current_implementation_source_sha256(repository_root)
    matching = [row for row in document.get("campaign_entries", [])
        if isinstance(row, dict) and provider in row.get("providers", [])
        and child.run_id in row.get("run_ids", {}).values()]
    return len(matching) == 1 and matching[0].get("implementation_source_sha256") == source


def build_provider_remote_stages(*, provider: str, campaign: Any, parent: Any, children: dict[str, Any],
        runtime: dict[str, Any], ledger: Any, reservation: Any, runner: Any,
        clock: Any, repository_root: Path, recovery_path: Path,
        archive_sink: dict[str, Any] | None = None,
        observer_progress_callback: Callable[[Any, Any, Any, Any, Mapping[str, Any], dict[str, Any]], None] | None = None,
        day_checkpoint_callback: Callable[[Any, Any, Any, Any, Mapping[str, Any], dict[str, Any], Any], None] | None = None,
        sleep: Callable[[float], None] = time.sleep):
    """Bind real F02/F03/F04/retrieval adapters to one accepted reservation.

    The callbacks hold only evidence observed during this attempt. Missing
    observations produce typed failed outcomes, while orchestration still
    calls close, retrieve and provider cleanup after resource creation.
    """
    from .access import ConnectionOutput, RemoteDeadline, _execute, _request
    from .bootstrap import materialize_build_identity_artifacts
    from .contracts.common import CommandOutcome, Evidence, StringEvidence
    from .contracts.measurements import CommandEvidence
    from .diagnostics import _declarations
    from .diagnostics import build_collection_context
    from .lifecycle_adapters import (RemoteStages,
        guest_duration, inventory_remote_workspace, prepare_remote_pair,
        run_remote_f03, start_remote_diagnostics, stop_remote_diagnostics,
        stop_vm_b_listeners)
    from .lifecycle_bundle import (build_remote_closed_inventory, lifecycle_declarations,
        retrieve_closed_bundle_with_ledger)
    from .orchestration import ProviderStageOutcome, _remaining_f11_allowance, update_archive_recovery
    from .lifecycle_guest import GuestRequest
    from .post_measurement_barrier import PostMeasurementBarrier

    selected = {str(getattr(value, "value", value)) for value in campaign.selected_providers}
    if provider not in children or set(children) != selected:
        raise ValueError("production remote stages require the complete selected provider child set")
    child = children[provider]
    observation = child.resolved_observation
    if (str(getattr(observation.provider, "value", observation.provider)) != provider
            or observation.mode != campaign.mode or observation.config_id != child.config_id
            or observation.experiment_id != child.experiment_id):
        raise ValueError("initialized provider observation identity does not match the child")
    barrier = None
    barrier_participant = None
    barrier_spec = runtime.get("post_measurement_barrier")
    calibration_automatic = (runtime.get("workflow_profile") == "all_cloud_calibration_v1"
        and runtime.get("calibration_plan_authority") is not None)
    day_automatic = (runtime.get("workflow_profile") in {"diagnostic_day_26h_v1", "diagnostic_day_27h_v1"}
        and runtime.get("day_plan_authority") is not None)
    week_transition = runtime.get("week_source_transition")
    week_authority = runtime.get("week_plan_authority")
    week_transition_plan = None
    week_archive_authorized = False
    week_archive_authorized = False
    if isinstance(week_authority, dict):
        source_root = Path(repository_root).resolve()
        from .week_plan_authority import current_implementation_source_sha256
        executing_source = current_implementation_source_sha256(source_root)
        if not _week_full_authority_admits_archive(reference=week_authority,
                provider=provider, child=child, repository_root=source_root):
            raise ValueError("WEEK archival authority does not admit this exact child and executing source")
        week_archive_authorized = True
    if week_transition is not None:
        if (not week_archive_authorized or not isinstance(week_transition, dict)
                or set(week_transition) != {"path", "sha256"}):
            raise ValueError("provider-local WEEK archival requires its exact source-transition plan and authority")
        plan_path = Path(week_transition["path"])
        if (not plan_path.is_absolute() or plan_path.is_symlink() or not plan_path.is_file()
                or hashlib.sha256(plan_path.read_bytes()).hexdigest() != week_transition["sha256"]):
            raise ValueError("WEEK source-transition plan is missing or changed")
        from .week_source_transition import validate_transition_plan
        week_transition_plan = validate_transition_plan(plan_path,
            executing_source_sha256=executing_source)
        replacement_authority = week_transition_plan["replacement"]["authority"]
        if (week_authority.get("path") != replacement_authority.get("path")
                or week_authority.get("sha256") != replacement_authority.get("sha256")):
            raise ValueError("WEEK runtime authority differs from the reviewed transition plan")
    independent_automatic = calibration_automatic or day_automatic
    provider_local_archive = independent_automatic or week_archive_authorized
    # In source-bound automatic CAL/DAY routes and any fully approved WEEK
    # scope, archival is provider-local: a failed peer must not hold a healthy
    # provider's closed results behind a cohort barrier. Each provider still
    # performs its own close, inventory,
    # integrity checks, upload/readback, restore and cleanup.
    generated_archive_barrier = (barrier_spec is None and archive_sink is not None
        and not provider_local_archive)
    if generated_archive_barrier:
        participants = []
        for selected_provider, selected_child in sorted(children.items()):
            entry_id = _generated_archive_entry_id(selected_child.resolved_observation,
                selected_child.run_id)
            participants.append({"entry_id": entry_id,
                "provider": selected_provider, "run_id": selected_child.run_id})
        barrier_id = "archive-post-close-" + hashlib.sha256(json.dumps(
            participants, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:24]
        barrier_spec = {"schema_version": 1, "barrier_id": barrier_id,
            "barrier_root": str(Path(archive_sink["archive_root"]) / ".post-measurement-barriers"),
            "participants": participants}
    if barrier_spec is not None:
        barrier = PostMeasurementBarrier(barrier_spec)
        entry_id = (_generated_archive_entry_id(observation, child.run_id) if generated_archive_barrier else
            _prepared_barrier_entry_id(observation, runtime))
        barrier_participant = _exact_barrier_participant(barrier.spec["participants"],
            entry_id=entry_id, provider=provider, run_id=child.run_id)
    measurement_start_barrier = None
    measurement_start_participant = None
    ready_triggered_start = False
    independent_ready_start = False
    start_spec = runtime.get("measurement_start_barrier")
    if start_spec is not None:
        independent_ready_start = start_spec.get("start_policy") == "independent_ready"
        if not independent_ready_start:
            measurement_start_barrier = PostMeasurementBarrier(start_spec)
        start_spec_for_identity = (start_spec if independent_ready_start
            else measurement_start_barrier.spec)
        ready_triggered_start = start_spec_for_identity.get("start_policy") == "all_ready"
        if independent_ready_start and not independent_automatic:
            raise ValueError("independent start requires the source-bound automatic CAL or DAY plan authority")
        day_entry = runtime.get("workflow_profile") in {"diagnostic_day_26h_v1", "diagnostic_day_27h_v1"}
        expected_count = 3 if calibration_automatic or day_entry else 6
        participant_rows = start_spec_for_identity.get("expected_participants",
            start_spec_for_identity.get("participants", []))
        if len(participant_rows) != expected_count:
            raise ValueError("measurement-start barrier has the wrong validation participant count")
        schedule_entry = getattr(observation, "schedule_entry", None)
        schedule_entry = getattr(schedule_entry, "value", None)
        entry_id = getattr(schedule_entry, "entry_id", None)
        if entry_id is None and (ready_triggered_start or independent_ready_start):
            entry_id = runtime.get("observer", {}).get("entry_id")
            expected_entries = ({"DAY"} if day_entry else
                {"CAL-S1"} if runtime.get("workflow_profile") == "all_cloud_calibration_v1"
                else {"V-S1", "V-S3"})
            if entry_id not in expected_entries:
                raise ValueError("ready-triggered barrier requires exact prepared runtime entry identity")
        entry_id = entry_id or child.run_id
        measurement_start_participant = _exact_barrier_participant(
            participant_rows, entry_id=entry_id,
            provider=provider, run_id=child.run_id)
        if (not ready_triggered_start and not independent_ready_start
                and not measurement_start_barrier.spec.get("start_utc")):
            raise ValueError("measurement-start barrier requires one frozen UTC start")
    revision = child.config_provenance.implementation_git_commit.value
    execution_revision = revision
    transition_sha256 = None
    if week_transition_plan is not None:
        transition_sha256 = week_transition_plan["plan_sha256"]
        replacement = week_transition_plan["replacement"]
        execution_revision = (replacement["implementation_commit"] + "+source-"
            + replacement["implementation_source_sha256"][:16])
    if not revision:
        raise ValueError("initialized implementation revision is unavailable")
    current = subprocess.run(["git", "-C", str(repository_root), "rev-parse", "HEAD"],
        check=True, capture_output=True, text=True).stdout.strip()
    expected_checkout_revision = _expected_checkout_revision(revision, week_transition_plan)
    if current != expected_checkout_revision:
        raise ValueError("executing checkout revision differs from the source-bound campaign revision")
    ref = next((item for item in parent.child_runs if str(item.provider) == provider), None)
    if ref is None:
        raise ValueError("initialized parent has no provider child result path")
    result_root = Path(ref.result_path)
    if not result_root.is_absolute():
        result_root = Path(repository_root) / result_root
    result_root = result_root.resolve(strict=True)
    attempts: dict[str, _Attempt] = {}
    cancel_event = threading.Event()
    control_lock = threading.Lock()
    control: dict[str, Any] = {"process_record": None, "verified_absent_at": None}

    def cancel():
        # This callback is deliberately nonblocking: the active F03 poll loop
        # owns the SSH stop operation and records whether process absence was
        # actually verified. Setting an Event alone is never reported as stop.
        cancel_event.set()
        if barrier is not None:
            try:
                barrier.abort("participant_cancelled", nonblocking=True)
            except (TimeoutError, InterruptedError):
                pass
            except Exception:
                pass
        with control_lock:
            return {"requested": True, "verified_stopped": False,
                    "invocation_id": (control["process_record"] or {}).get("invocation_id")}

    def pair_of(value: Any):
        pair = value if hasattr(value, "vm_a") else getattr(value, "deployment", None)
        if pair is None or pair.deployment_id != child.deployment_id:
            raise ValueError("provider output does not match the initialized deployment")
        return pair

    def deadline_for(deployment: Any, *, preparation_start: float | None = None):
        rid = reservation.reservation_id.value
        record = ledger.inspect()["reservations"].get(rid)
        if not isinstance(record, dict) or record.get("session") != ledger.controller_session_id:
            raise ValueError("accepted reservation timing or controller session is unavailable")
        cap_start = float(record["cap_start_monotonic"])
        cap_end = cap_start + float(record["cap_seconds"])
        trigger = float(record.get("provider_trigger_monotonic", cap_end))
        overall = min(cap_end, trigger)
        started = clock.monotonic() if preparation_start is None else preparation_start
        return RemoteDeadline(readiness_deadline_monotonic=min(overall,
                started + float(runtime["allowance"].readiness_seconds)),
            overall_deadline_monotonic=overall,
            cleanup_reserve_seconds=float(runtime["allowance"].cleanup_seconds),
            cap_started_at=reservation.cap_started_at.value,
            cap_expires_at=reservation.expires_at.value)

    def attempt(deployment: Any, provision: Any) -> _Attempt:
        item = attempts.get(deployment.deployment_id)
        if item is not None:
            return item
        pair = pair_of(provision)
        connection = ConnectionOutput.from_deployment(pair, runtime["access"]["timeouts"])
        item = _Attempt(deployment, connection, deadline_for(deployment), child,
            observation, result_root, execution_revision, initialization_revision=revision,
            diagnostics={}, closures={}, inventories={})
        attempts[deployment.deployment_id] = item
        return item

    def prepare(deployment: Any, provision: Any):
        try:
            if cancel_event.is_set():
                return ProviderStageOutcome("prepare", False, {"failure": "controller cancellation was requested"})
            item = attempt(deployment, provision)
            started = clock.monotonic()
            item.deadline = deadline_for(deployment, preparation_start=started)
            item.prepared = prepare_remote_pair(item.connection,
                bootstrap_config=runtime["access"]["bootstrap"],
                readiness_config=runtime["access"]["readiness"], runner=runner,
                deadline=item.deadline, source_root=repository_root,
                source_revision=item.source_revision,
                initialization_revision=item.initialization_revision,
                transition_plan_sha256=transition_sha256,
                remote_root=runtime["access"]["guest_remote_root"], clock=clock.monotonic)
            free_check = runtime.get("guest_free_space_preflight")
            if item.prepared.succeeded and free_check is not None:
                checks = []
                from .access import _action, _request
                from .contracts.common import CommandOutcome
                floor = free_check["minimum_free_bytes"]
                for role, vm in (("vm_a", item.connection.vm_a), ("vm_b", item.connection.vm_b)):
                    remaining = item.deadline.remaining(clock.monotonic, readiness=True)
                    timeout = min(float(free_check["command_timeout_seconds"]),
                        float(runtime["access"]["timeouts"].command_seconds), remaining)
                    if timeout <= 0:
                        raise TimeoutError("DAY guest free-space preflight exceeded the original preparation deadline")
                    request = _request(f"f09-day-guest-free-space-{role}", vm,
                        ["df", "-B1", "--output=avail", "--", runtime["access"]["bootstrap"].workspace],
                        timeout)
                    result = _execute(runner, request)
                    action = _action(request.action_id, request.action_type, vm, request, result)
                    entry = {"role": role, "action": action.model_dump(mode="json")}
                    try:
                        free_bytes = _parse_day_guest_free_bytes(result, minimum_free_bytes=floor)
                        entry.update(free_bytes=free_bytes, observed_at=result.finished_at.isoformat())
                    except Exception as exc:
                        entry["failure"] = f"{type(exc).__name__}: {exc}"
                        checks.append(entry)
                        guest_evidence = {"required_free_bytes": floor, "roles": checks, "status": "failed"}
                        from .orchestration import update_provider_guest_free_space
                        update_provider_guest_free_space(recovery_path, provider, guest_evidence)
                        item.prepared = type(item.prepared)("prepare", False, {
                            **dict(item.prepared.evidence), "guest_free_space": guest_evidence})
                        break
                    checks.append(entry)
                if item.prepared.succeeded:
                    guest_evidence = {"required_free_bytes": floor, "roles": checks, "status": "passed"}
                    from .orchestration import update_provider_guest_free_space
                    update_provider_guest_free_space(recovery_path, provider, guest_evidence)
                    item.prepared.evidence["guest_free_space"] = guest_evidence
            if (not item.prepared.succeeded and ready_triggered_start and
                measurement_start_barrier is not None):
                try:
                    measurement_start_barrier.abort("participant_preparation_failed", nonblocking=True)
                except Exception:
                    pass
            return item.prepared
        except Exception as exc:
            if ready_triggered_start and measurement_start_barrier is not None:
                try:
                    measurement_start_barrier.abort("participant_preparation_failed", nonblocking=True)
                except Exception:
                    pass
            return ProviderStageOutcome("prepare", False,
                {"failure": "remote preparation failed", "failure_type": type(exc).__name__,
                 "failure_message": str(exc)[:240]})

    def stabilize(deployment: Any, provision: Any):
        try:
            if cancel_event.is_set():
                if ready_triggered_start and measurement_start_barrier is not None:
                    measurement_start_barrier.abort("participant_cancelled_during_stabilization", nonblocking=True)
                return ProviderStageOutcome("stabilize", False, {"failure": "controller cancellation was requested"})
            item = attempt(deployment, provision)
            prepared = item.prepared
            if prepared is None or not prepared.succeeded:
                if ready_triggered_start and measurement_start_barrier is not None:
                    measurement_start_barrier.abort("participant_preparation_failed", nonblocking=True)
                return ProviderStageOutcome("stabilize", False,
                    {"failure": "successful F02 bootstrap, readiness and runtime staging are required"})
            allowance = _remaining_f11_allowance(runtime["allowance"], "measurement")
            fit = ledger.check_stage_fit(reservation.reservation_id.value,
                stage="measurement", remaining=allowance)
            if not fit.eligible:
                if ready_triggered_start and measurement_start_barrier is not None:
                    measurement_start_barrier.abort("participant_original_deadline_cannot_fit", nonblocking=True)
                return ProviderStageOutcome("stabilize", False,
                    {"failure": "F11 measurement remainder is insufficient", "reasons": fit.reason_codes})
            start_mono, start_utc = clock.monotonic(), clock.utc_now()
            slot = item.observation.scheduled_start
            if measurement_start_barrier is not None and not ready_triggered_start:
                frozen_start = datetime.fromisoformat(
                    measurement_start_barrier.spec["start_utc"].replace("Z", "+00:00"))
                if slot is None or abs((slot - frozen_start).total_seconds()) > 1e-6:
                    raise ValueError("paired scheduled_start must equal its source-bound frozen UTC start")
                until_slot = (frozen_start - start_utc).total_seconds()
                if until_slot <= 60.0:
                    raise TimeoutError("paired preparation did not finish at least 60 seconds before frozen start")
                wait_until = start_mono + max(60.0, until_slot - 60.0)
            else:
                # Ordinary single-run scheduling retains its existing wait behavior.
                wait_until = max(start_mono + 60.0,
                    start_mono + max(0.0, (slot - start_utc).total_seconds()) if slot else start_mono)
            if wait_until + allowance.measurement_seconds + allowance.retrieval_seconds + allowance.cleanup_seconds > item.deadline.overall_deadline_monotonic:
                return ProviderStageOutcome("stabilize", False,
                    {"failure": "stabilization and remaining stages do not fit the original cap"})
            _wait_for_stabilization(wait_until=wait_until, deadline=item.deadline,
                clock=clock.monotonic, cancelled=cancel_event.is_set, sleep=sleep)
            end_mono, end_utc = clock.monotonic(), clock.utc_now()
            item.stable = {"started_at": start_utc, "finished_at": end_utc,
                "elapsed_seconds": end_mono-start_mono, "scheduled_start": slot}
            return ProviderStageOutcome("stabilize", end_mono-start_mono >= 60.0, item.stable)
        except Exception as exc:
            if ready_triggered_start and measurement_start_barrier is not None:
                try:
                    measurement_start_barrier.abort("participant_stabilization_failed", nonblocking=True)
                except Exception:
                    pass
            return ProviderStageOutcome("stabilize", False,
                {"failure": f"{type(exc).__name__}: stabilization failed"})

    def measure(deployment: Any, provision: Any):
        try:
            if cancel_event.is_set():
                if ready_triggered_start and measurement_start_barrier is not None:
                    measurement_start_barrier.abort("participant_cancelled_before_measurement", nonblocking=True)
                return ProviderStageOutcome("measure", False, {"failure": "controller cancellation was requested"})
            item = attempt(deployment, provision)
            if item.stable is None or item.prepared is None or not item.prepared.succeeded:
                return ProviderStageOutcome("measure", False,
                    {"failure": "successful preparation and stabilization are required"})
            if measurement_start_barrier is not None and ready_triggered_start:
                allowance = runtime["allowance"]
                latest = _latest_common_measurement_start(item.deadline.cap_expires_at, allowance, provider)
                measurement_start_barrier.signal_ready(measurement_start_participant,
                    latest.astimezone(timezone.utc).isoformat(), deadline=item.deadline,
                    clock=clock.monotonic, utc_now=clock.utc_now)
                released = measurement_start_barrier.wait_released(deadline=item.deadline,
                    clock=clock.monotonic, cancelled=cancel_event.is_set, sleep=sleep,
                    utc_now=clock.utc_now)
                release_utc = datetime.fromisoformat(released["release_utc"])
                release_delay = (release_utc - clock.utc_now()).total_seconds()
                required_after_start = (float(allowance.measurement_seconds)
                    + float(allowance.measurement_shutdown_seconds)
                    + float(allowance.retrieval_seconds) + float(allowance.cleanup_seconds))
                if release_delay + required_after_start > item.deadline.remaining(clock.monotonic):
                    measurement_start_barrier.abort("common_release_outside_original_deadline",
                        deadline=item.deadline, clock=clock.monotonic, nonblocking=True)
                    raise TimeoutError("common ready-triggered start no longer fits the original cap")
                if release_delay > 0:
                    target_mono = clock.monotonic() + release_delay
                    while clock.monotonic() < target_mono:
                        if cancel_event.is_set():
                            measurement_start_barrier.abort("participant_cancelled_before_common_start",
                                deadline=item.deadline, clock=clock.monotonic, nonblocking=True)
                            raise InterruptedError("cancelled before common ready-triggered start")
                        sleep(min(0.25, target_mono - clock.monotonic()))
                if clock.utc_now().astimezone(timezone.utc) < release_utc.astimezone(timezone.utc):
                    measurement_start_barrier.abort("utc_monotonic_start_mapping_was_early",
                        deadline=item.deadline, clock=clock.monotonic, nonblocking=True)
                    raise TimeoutError("monotonic ready-trigger start preceded the persisted UTC release")
            elif measurement_start_barrier is not None and not independent_ready_start:
                measurement_start_barrier.signal_terminal(measurement_start_participant,
                    succeeded=True, deadline=item.deadline, clock=clock.monotonic)
                measurement_start_barrier.wait_released(deadline=item.deadline,
                    clock=clock.monotonic, cancelled=cancel_event.is_set, sleep=sleep)
                frozen_start = datetime.fromisoformat(
                    measurement_start_barrier.spec["start_utc"].replace("Z", "+00:00"))
                now_utc = clock.utc_now()
                if now_utc >= frozen_start:
                    measurement_start_barrier.abort("participants_not_ready_before_frozen_start",
                        deadline=item.deadline, clock=clock.monotonic, nonblocking=True)
                    raise TimeoutError("paired participants missed the frozen measurement start")
                delay = (frozen_start - now_utc).total_seconds()
                if delay > item.deadline.remaining(clock.monotonic, cleanup=True):
                    measurement_start_barrier.abort("frozen_start_outside_original_deadline",
                        deadline=item.deadline, clock=clock.monotonic, nonblocking=True)
                    raise TimeoutError("frozen measurement start exceeds the original deadline")
                required_after_start = (sum(float(unit.measured_seconds) for unit in item.observation.measurement_units)
                    + float(runtime["allowance"].measurement_shutdown_seconds)
                    + float(runtime["allowance"].retrieval_seconds))
                if delay + required_after_start > item.deadline.remaining(clock.monotonic, cleanup=True):
                    measurement_start_barrier.abort("measurement_and_retrieval_do_not_fit_original_deadline",
                        deadline=item.deadline, clock=clock.monotonic, nonblocking=True)
                    raise TimeoutError("frozen start leaves insufficient measured and retrieval time before cleanup reserve")
                target_mono = clock.monotonic() + max(0.0, delay)
                while clock.monotonic() < target_mono:
                    if cancel_event.is_set() or item.deadline.remaining(clock.monotonic, cleanup=True) <= required_after_start:
                        measurement_start_barrier.abort("cancelled_or_cap_too_short_before_frozen_start",
                            deadline=item.deadline, clock=clock.monotonic, nonblocking=True)
                        raise InterruptedError("frozen measurement start wait lost its original cap fit")
                    sleep(min(0.25, target_mono - clock.monotonic()))
                if clock.utc_now() < frozen_start:
                    measurement_start_barrier.abort("utc_monotonic_start_mapping_was_early",
                        deadline=item.deadline, clock=clock.monotonic, nonblocking=True)
                    raise TimeoutError("monotonic start mapping preceded the frozen UTC boundary")
            elif independent_ready_start:
                allowance = runtime["allowance"]
                latest = _latest_common_measurement_start(item.deadline.cap_expires_at,
                    allowance, provider)
                now_utc = clock.utc_now().astimezone(timezone.utc)
                dispatch = runtime.get("dispatch_window_utc")
                if dispatch is not None:
                    lower = datetime.fromisoformat(dispatch["not_before_utc"].replace("Z", "+00:00"))
                    upper = datetime.fromisoformat(dispatch["not_after_utc"].replace("Z", "+00:00"))
                    if now_utc < lower:
                        delay = (lower - now_utc).total_seconds()
                        required_after_start = (float(allowance.measurement_seconds)
                            + float(allowance.measurement_shutdown_seconds)
                            + float(allowance.retrieval_seconds) + float(allowance.cleanup_seconds))
                        if delay + required_after_start > item.deadline.remaining(clock.monotonic):
                            raise TimeoutError("independent start window cannot fit the original cap")
                        target = clock.monotonic() + delay
                        while clock.monotonic() < target:
                            if cancel_event.is_set():
                                raise InterruptedError("cancelled while waiting for independent CAL start window")
                            sleep(min(0.25, target - clock.monotonic()))
                        now_utc = clock.utc_now().astimezone(timezone.utc)
                    if now_utc > upper:
                        raise TimeoutError("independent provider is outside its frozen dispatch window")
                if now_utc > latest:
                    raise TimeoutError("independent measurement no longer fits its original cap")
                item.independent_measurement_start = now_utc
            pair, connection = pair_of(provision), item.connection
            bootstrap = item.prepared.evidence["bootstrap"]
            guest_runtime = item.prepared.evidence["guest_runtime"]
            mode = str(getattr(item.observation.mode, "value", item.observation.mode))
            total_seconds = (max(float(unit.measured_seconds) for unit in item.observation.measurement_units)
                if mode == "diagnostic_day" else
                sum(float(unit.measured_seconds) for unit in item.observation.measurement_units))
            # Diagnostics span the admitted measurement-stage allowance, not
            # only measured probe seconds; the separate shutdown allowance
            # keeps them alive through bounded F03/F04 closure.
            diagnostic_duration = (float(runtime["allowance"].measurement_seconds)
                + float(runtime["allowance"].measurement_shutdown_seconds))
            for role in ("vm_a", "vm_b"):
                context = build_collection_context(pair, role=role,
                    interface=runtime["access"]["diagnostic_interfaces"][provider][role],
                    # The controller validates the standalone F04 context, but
                    # the workspace is a guest POSIX path (often under /var,
                    # a macOS symlink). Validate its shape against a local
                    # no-symlink path, then bind the declared guest path.
                    output_root=repository_root / ".f09-remote-workspace" / deployment.deployment_id / role,
                    duration_seconds=max(total_seconds, diagnostic_duration), prepared=bootstrap)
                context["output_root"] = runtime["access"]["bootstrap"].workspace
                item.diagnostics[role] = start_remote_diagnostics(connection, context,
                    runner=runner, remote_root=str(Path(guest_runtime.remote_root) / "diagnostics-control"),
                    deadline=item.deadline, clock=clock.monotonic)

            # Bracket a trusted guest UTC observation over the authenticated VM-A
            # control channel. Full round-trip time is charged as uncertainty.
            vm = connection.vm_a
            before_mono, before_utc = clock.monotonic(), clock.utc_now()
            request = _request(f"f09-control-clock-{deployment.deployment_id}", vm,
                ["date", "-u", "+%Y-%m-%dT%H:%M:%S.%NZ"],
                min(connection.timeouts.command_seconds, item.deadline.remaining(clock.monotonic)))
            response = _execute(runner, request)
            after_mono, after_utc = clock.monotonic(), clock.utc_now()
            if response.outcome != CommandOutcome.SUCCEEDED:
                raise RuntimeError("authenticated guest UTC control observation failed")
            guest_now = datetime.fromisoformat(response.stdout.strip().replace("Z", "+00:00"))
            roundtrip = after_mono - before_mono
            active_end = item.deadline.overall_deadline_monotonic - float(runtime["allowance"].retrieval_seconds) - float(runtime["allowance"].cleanup_seconds)
            controller_remaining = active_end - after_mono
            effective_deadline = min(item.deadline.cap_expires_at,
                after_utc + __import__("datetime").timedelta(seconds=active_end-after_mono))
            safe = guest_duration(effective_deadline_utc=effective_deadline,
                guest_now_utc=guest_now, controller_observed_remaining=controller_remaining,
                transport_elapsed_seconds=roundtrip, clock_uncertainty_seconds=roundtrip)
            builds = bootstrap.builds
            tool_identity = {str(build.tool): StringEvidence(value=build.binary_version)
                for build in builds if build.role == "vm_a"}
            receiver_commands = []
            for listener in bootstrap.listeners:
                build = next((row for row in builds if row.role == "vm_b" and row.tool == listener.tool
                              and row.binary_path == listener.binary_path), None)
                if build is None or listener.state != "active":
                    continue
                action_id = f"f02r-vm_b-listener-{listener.tool}"
                listener_action = next((action for action in bootstrap.actions
                    if action.action_id == action_id), None)
                if listener.tool not in {"sockperf", "iperf3"}:
                    continue
                if listener_action is None or not isinstance(listener_action.request, Mapping):
                    raise ValueError(f"prepared {listener.tool} listener lacks its original launch request")
                request_argv = listener_action.request.get("argv")
                if not isinstance(request_argv, list) or len(request_argv) < 1:
                    raise ValueError(f"prepared {listener.tool} listener launch argv is unavailable")
                remote_command = request_argv[-1]
                if not isinstance(remote_command, str):
                    raise ValueError(f"prepared {listener.tool} listener launch command is unavailable")
                remote_argv = shlex.split(remote_command)
                if not remote_argv or remote_argv[0] != "sudo" or "systemd-run" not in remote_argv:
                    raise ValueError(f"prepared {listener.tool} listener launch request is not the recorded F02 systemd unit")
                result_data = listener_action.result
                receiver_commands.append(CommandEvidence(schema_version=2,
                    request={"argv": list(remote_argv), "action_id": action_id,
                        "acquisition_invocation_id": action_id},
                    result={"action_id": action_id,
                        "outcome": result_data.get("outcome", "succeeded"),
                        "started_at": result_data.get("started_at"),
                        "finished_at": result_data.get("finished_at"),
                        "duration_seconds": result_data.get("duration_seconds", 0),
                        "exit_code": result_data.get("exit_code"),
                        "stdout": result_data.get("stdout", ""), "stderr": result_data.get("stderr", "")},
                    producer="vm_b", deployment_id=deployment.deployment_id,
                    unit_id=next((unit.unit_id for unit in item.observation.measurement_units
                                  if str(getattr(unit.phase, "value", unit.phase)) == "multi_flow"), None),
                    binary_version=StringEvidence(value=build.binary_version),
                    source_identity=StringEvidence(value=build.source_reference),
                    monotonic_started=Evidence(unavailable_reason="bootstrap transport has no guest process monotonic start"),
                    monotonic_finished=Evidence(unavailable_reason="bootstrap transport has no guest process monotonic finish"),
                    started_at=Evidence(unavailable_reason="bootstrap transport timing is not native process timing"),
                    finished_at=Evidence(unavailable_reason="bootstrap transport timing is not native process timing")))
            guest_request = GuestRequest(schema_version=2, identity=pair.identity,
                observation=item.observation, b_private_ipv4=connection.private_ipv4_b,
                output_root=Path(runtime["access"]["bootstrap"].workspace),
                effective_deadline_utc=effective_deadline, safe_remaining_seconds=safe,
                clock_uncertainty_seconds=roundtrip, source_revision=guest_runtime.source_revision,
                expected_source_revision=item.source_revision,
                package_root=Path(guest_runtime.remote_root) / "source" / "cloud_network_benchmark",
                package_sha256=guest_runtime.package_sha256,
                shutdown_grace_seconds=float(runtime["allowance"].measurement_shutdown_seconds),
                tool_identity=tool_identity,
                build_observations=[build.model_dump(mode="json") for build in builds],
                receiver_command_evidence=[command.model_dump(mode="json") for command in receiver_commands],
                source_artifact_records=[],
                observer_progress_enabled=(week_archive_authorized
                    and runtime.get("observer") is not None))
            item.guest = run_remote_f03(connection, guest_request, runner=runner,
                runtime=guest_runtime, deadline=item.deadline, clock=clock.monotonic,
                cancel_event=cancel_event, sleep=sleep,
                on_process_record=lambda record: _record_f03_process(record, control, control_lock, item),
                on_observer_progress=(lambda progress: observer_progress_callback(
                    deployment, pair, connection, bootstrap, item.diagnostics or {}, progress)
                    if observer_progress_callback is not None else None),
                on_day_checkpoint=((lambda progress: day_checkpoint_callback(
                    deployment, pair, connection, bootstrap, item.diagnostics or {}, progress, item.deadline))
                    if day_checkpoint_callback is not None else None))
            if item.guest.failure and "process_group_stopped" in item.guest.failure:
                item.f03_process_absent_at = clock.utc_now()
                control["verified_absent_at"] = item.f03_process_absent_at
            item.guest = __import__("dataclasses").replace(item.guest,
                receiver_command_evidence=tuple(receiver_commands))
            item.measurement_ended_at = (item.guest.outcome.guest_finished_at
                if item.guest.outcome is not None else after_utc)
            return ProviderStageOutcome("measure", item.guest.outcome is not None
                and item.guest.outcome.outcome == "succeeded", item.guest)
        except Exception as exc:
            return _measurement_failure_outcome(exc)

    def close(deployment: Any, provision: Any):
        try:
            item = attempt(deployment, provision)
            if (item.listener_closure is not None and item.closures is not None
                    and {"vm_a", "vm_b", "vm_a_measurement_closed_at"} <= set(item.closures)
                    and all(item.closures[role].state == "closed" and item.closures[role].closed_at is not None
                            and not item.closures[role].failures for role in ("vm_a", "vm_b"))
                    and item.listener_closure.closed and item.listener_closure.closed_at is not None
                    and not item.listener_closure.failures):
                if barrier is not None:
                    barrier.signal_terminal(barrier_participant, succeeded=True,
                        deadline=item.deadline, clock=clock.monotonic)
                return ProviderStageOutcome("close", True,
                    {"diagnostics": item.closures, "listeners": item.listener_closure,
                     "measurement_ended_at": item.measurement_ended_at})
            if item.measurement_ended_at is None:
                item.measurement_ended_at = clock.utc_now()
            for role in ("vm_a", "vm_b"):
                prior = (item.closures or {}).get(role)
                if (prior is not None and prior.state == "closed" and prior.closed_at is not None
                        and not prior.failures):
                    continue
                process = (item.diagnostics or {}).get(role)
                if process is not None:
                    item.closures[role] = stop_remote_diagnostics(item.connection, process,
                        runner=runner, deadline=item.deadline, clock=clock.monotonic)
            if item.listener_closure is None or not item.listener_closure.closed or item.listener_closure.failures:
                prepared_bootstrap = (item.prepared.evidence.get("bootstrap")
                    if item.prepared is not None and isinstance(item.prepared.evidence, Mapping) else None)
                item.listener_closure = stop_vm_b_listeners(item.connection, runner=runner,
                    deadline=item.deadline,
                    expected_listeners=getattr(prepared_bootstrap, "listeners", ()),
                    clock=clock.monotonic)
            closures = item.closures or {}
            measurement_closed_at = (item.guest.outcome.guest_finished_at if item.guest and item.guest.outcome
                else item.f03_process_absent_at)
            valid = (set(closures) == {"vm_a", "vm_b"}
                and all(value.state == "closed" and value.closed_at is not None and not value.failures
                        for value in closures.values())
                and item.listener_closure.closed and item.listener_closure.closed_at is not None
                and not item.listener_closure.failures
                and item.guest is not None and measurement_closed_at is not None)
            item.closures["vm_a_measurement_closed_at"] = measurement_closed_at
            if barrier is not None:
                barrier.signal_terminal(barrier_participant, succeeded=valid,
                    deadline=item.deadline, clock=clock.monotonic)
            return ProviderStageOutcome("close", valid,
                {"diagnostics": closures, "listeners": item.listener_closure,
                 "measurement_ended_at": item.measurement_ended_at})
        except Exception as exc:
            if barrier is not None:
                try:
                    barrier.signal_terminal(barrier_participant, succeeded=False,
                        deadline=item.deadline, clock=clock.monotonic)
                except Exception:
                    pass
            return ProviderStageOutcome("close", False,
                {"failure": f"{type(exc).__name__}: producer closure failed"})

    def retrieve(deployment: Any, provision: Any):
        actions = []
        try:
            item = attempt(deployment, provision)
            if barrier is not None:
                # Close callbacks write only genuine observed terminal results.
                # Archive, retrieval, and upload cannot start until every
                # source-bound participant has reached successful closure.
                barrier.wait_released(deadline=item.deadline, clock=clock.monotonic,
                    cancelled=cancel_event.is_set, sleep=sleep)
            closures = item.closures or {}
            close_a, close_b = closures.get("vm_a"), closures.get("vm_b")
            if (close_a is None or close_b is None or close_a.closed_at is None or close_b.closed_at is None
                    or item.listener_closure is None or item.measurement_ended_at is None):
                return ProviderStageOutcome("retrieve", False,
                    {"failure": "both producer closures and measurement terminal time are required"})
            # Do not start another workspace inventory after a durable paid
            # result-transfer exhaustion. Cleanup remains in the outer flow.
            state = ledger.inspect()
            rec = state["reservations"].get(reservation.reservation_id.value)
            if rec is None:
                return ProviderStageOutcome("retrieve", False, {"failure": "retrieval reservation is unavailable"})
            if rec.get("execution_scope") == "paid_request":
                paid_retrieval = True
                transfer = rec.get("result_transfer", {}).get(provider)
                if (state.get("budget_blocked")
                        or transfer is None or transfer["debited_bytes"] >= transfer["payload_limit_bytes"]):
                    return ProviderStageOutcome("retrieve", False,
                        {"failure": "result_transfer_allowance_exhausted"})
            else:
                paid_retrieval = False
            declarations = lifecycle_declarations(item.observation.artifact_layout,
                mode=item.observation.mode, measurement_units=item.observation.measurement_units,
                schedule_supplied=item.observation.schedule_entry.value is not None,
                build_observations=item.prepared.evidence["bootstrap"].builds)
            for role in ("vm_a", "vm_b"):
                declarations.extend(_declarations(role))
            unique = {}
            for declaration in declarations:
                previous = unique.get(declaration.artifact_id)
                if previous is not None and previous != declaration:
                    raise ValueError("artifact declaration identity is contradictory")
                unique[declaration.artifact_id] = declaration
            for role in ("vm_a", "vm_b"):
                role_declarations = [declaration for declaration in unique.values()
                    if str(getattr(declaration.producer, "value", declaration.producer)) == role]
                item.inventories[role] = inventory_remote_workspace(item.connection, role=role,
                    workspace=runtime["access"]["bootstrap"].workspace, runner=runner,
                    deadline=item.deadline, clock=clock.monotonic,
                    declarations=role_declarations)
            if any(value.failures for value in item.inventories.values()):
                inventory_failures = [
                    {"category": "remote_inventory_failed", "role": role, "message": failure}
                    for role, inventory in item.inventories.items()
                    for failure in inventory.failures]
                inventory_actions = [
                    action for inventory in item.inventories.values()
                    for action in inventory.actions]
                return ProviderStageOutcome("retrieve", False,
                    {"failure": "one or more remote inventories are incomplete",
                     "failures": inventory_failures, "actions": inventory_actions})
            materialized = materialize_build_identity_artifacts(item.result_root,
                deployment.deployment_id, item.prepared.evidence["bootstrap"].builds)
            closure_times = {
                "vm_a": max(item.measurement_ended_at, close_a.closed_at),
                "vm_b": max(close_b.closed_at, item.listener_closure.closed_at),
            }
            manifest = build_remote_closed_inventory(
                identity=pair_of(provision).identity.model_dump(mode="json"),
                deployment_id=deployment.deployment_id,
                remote_workspace=runtime["access"]["bootstrap"].workspace,
                declarations=list(unique.values()),
                remote_files={role: item.inventories[role].files for role in ("vm_a", "vm_b")},
                source_vm_ids={"vm_a": item.connection.vm_a.host, "vm_b": item.connection.vm_b.host},
                measurement_ended_at=item.measurement_ended_at, closure=closure_times,
                timeout_seconds=item.connection.timeouts.transfer_seconds,
                controller_materialized_ids=[record.artifact_id for record in materialized])
            item.manifest = manifest
            if archive_sink is None:
                item.retrieval = retrieve_closed_bundle_with_ledger(ledger=ledger,
                    reservation_id=reservation.reservation_id.value, recovery_path=recovery_path,
                    allowance=_remaining_f11_allowance(runtime["allowance"], "retrieval"),
                    connection=item.connection, manifest=manifest, runner=runner,
                    filesystem=item.result_root, deadline=item.deadline,
                    provider_trigger=deployment.expiry.value.expires_at.value,
                    retry_seconds=float(runtime["copy_retry_seconds"]), now_utc=clock.utc_now,
                    clock=clock.monotonic, compressed_transfer=True)
            else:
                from .gcs_archive import google_cloud_storage_backend, publish_guest_archive_parts
                from .guest_archive import create_remote_guest_archive
                from .retrieval import RetrievalResult
                import hashlib
                bucket = archive_sink["bucket"]
                max_staging = int(archive_sink["maximum_staging_bytes"])
                max_archive = int(archive_sink["maximum_archive_bytes"])
                min_free = int(archive_sink["minimum_controller_free_bytes"])
                staging_root = Path(archive_sink["staging_directory"])
                if staging_root.is_symlink() or not staging_root.is_dir():
                    raise ValueError("configured controller one-part staging directory is unavailable")
                fit = ledger.check_stage_fit(reservation.reservation_id.value, stage="retrieval",
                    remaining=_remaining_f11_allowance(runtime["allowance"], "retrieval"))
                if getattr(fit, "eligible", None) is not True:
                    raise ValueError("result-transfer retrieval stage is not admitted by the current ledger")
                max_part = min(max_staging, 0xFFFFFFFF)
                guest_archives = []
                total_projection = 0
                inventory_by_role = {}
                for role in ("vm_a", "vm_b"):
                    rows_by_path = {row["path"]: dict(row) for row in item.inventories[role].files}
                    workspace = Path(manifest.remote_workspace)
                    selected = []
                    for native in manifest.items:
                        if native.source_role != role:
                            continue
                        try:
                            relative = Path(native.source_path).relative_to(workspace).as_posix()
                        except ValueError as exc:
                            raise ValueError("closed native source path escaped the measured workspace") from exc
                        row = rows_by_path.get(relative)
                        if (row is None or row["size_bytes"] != native.expected_size_bytes
                                or row["sha256"] != native.expected_sha256):
                            raise ValueError("closed role inventory differs from its declared native artifacts")
                        selected.append(row)
                    if not selected:
                        raise ValueError(f"closed native inventory has no declared artifacts for {role}")
                    inventory_by_role[role] = selected
                    rows = selected
                    from .closed_archive import projected_archive_upper_bound
                    total_projection += projected_archive_upper_bound(sum(row["size_bytes"] for row in rows), len(rows))
                if total_projection > max_archive:
                    raise ValueError("closed guest archives exceed the configured aggregate archive byte bound")
                for role in ("vm_a", "vm_b"):
                    guest_dir = f"/tmp/cnb-closed-{deployment.deployment_id}-{role}"
                    guest_archive = create_remote_guest_archive(item.connection, role=role,
                        source_directory=manifest.remote_workspace, archive_directory=guest_dir,
                        expected_inventory=inventory_by_role[role],
                        maximum_part_bytes=max_part, maximum_archive_bytes=max_archive,
                        minimum_free_bytes=int(archive_sink.get("minimum_guest_free_bytes", min_free)),
                        runner=runner, deadline=item.deadline, clock=clock.monotonic)
                    guest_archives.append(guest_archive)
                    actions.extend(guest_archive["actions"])
                part_counter = 0
                def fetch_part(role: str, part: dict) -> Path:
                    nonlocal part_counter
                    part_counter += 1
                    remaining = item.deadline.remaining(clock.monotonic, cleanup=True)
                    size = part["size_bytes"]
                    if (remaining <= 0 or size > max_staging
                            or archive_sink["controller_quota_free_bytes"] < size + min_free):
                        raise OSError("one bounded guest part does not fit the original retrieval window or staging quota")
                    if paid_retrieval:
                        attempt_id = f"{deployment.deployment_id}:guest-archive:{role}:{part['path']}"
                        if not ledger.debit_result_transfer(reservation.reservation_id.value,
                                provider=provider, attempt_id=attempt_id, maximum_payload_bytes=size):
                            raise ValueError("result-transfer ledger denied this exact guest part")
                    destination = staging_root / f".{deployment.deployment_id}-{role}-{part_counter:06d}.part"
                    archive_dir = next(row["archive_directory"] for row in guest_archives if row["role"] == role)
                    return _fetch_bounded_guest_archive_part(runner=runner, connection=item.connection,
                        role=role, source_path=f"{archive_dir}/{part['path']}",
                        destination=destination, staging_directory=staging_root, size_bytes=size,
                        maximum_staging_bytes=max_staging, minimum_free_bytes=min_free,
                        controller_quota_free_bytes=archive_sink["controller_quota_free_bytes"],
                        deadline=item.deadline, clock=clock.monotonic,
                        action_id=f"f09-guest-part-{deployment.deployment_id}-{role}-{part_counter}",
                        actions=actions)
                backend = archive_sink.get("backend") or google_cloud_storage_backend(archive_sink)
                archive_status = publish_guest_archive_parts(guest_archives=guest_archives,
                    fetch_part=fetch_part, staging_directory=staging_root, backend=backend,
                    bucket=bucket, provider=provider, experiment_id=child.experiment_id,
                    run_id=pair_of(provision).identity.run_id, maximum_part_bytes=max_part,
                    maximum_archive_bytes=max_archive, minimum_controller_free_bytes=min_free,
                    controller_quota_free_bytes=archive_sink["controller_quota_free_bytes"],
                    closed_inventory=manifest.model_dump(mode="json"), deadline=item.deadline,
                    clock=clock.monotonic,
                    object_progress=lambda status: update_archive_recovery(
                        recovery_path, provider, status))
                archive_status["actions"] = actions
                item.retrieval = RetrievalResult(complete=True, cleanup_required=True,
                    actions=actions, records=[], failures=[],
                    archive_status={**archive_status, "validation_state": "archive_pending_validation"})
            return ProviderStageOutcome("retrieve", item.retrieval.complete
                and not item.retrieval.failures, item.retrieval)
        except Exception as exc:
            actions.extend(getattr(exc, "actions", []))
            partial_objects = getattr(exc, "partial_objects", None)
            if isinstance(partial_objects, list):
                from .retrieval import RetrievalResult
                archive_status = {"status": "failed", "verified": False,
                    "partial_objects": partial_objects,
                    "error": f"{type(exc).__name__}: {exc}"}
                failed_retrieval = RetrievalResult(complete=False, cleanup_required=True,
                    actions=actions, records=[], failures=[{"category": "archive_publish_failed",
                        "message": f"{type(exc).__name__}: {exc}"}], archive_status=archive_status)
                return ProviderStageOutcome("retrieve", False, failed_retrieval)
            return ProviderStageOutcome("retrieve", False,
                {"failure": f"{type(exc).__name__}: closed bundle retrieval failed",
                 "details": [(error.get("loc"), error.get("msg")) for error in exc.errors()]
                    if hasattr(exc, "errors") else str(exc),
                 "actions": actions})

    return RemoteStages(prepare=prepare, stabilize=stabilize, measure=measure,
        close=close, retrieve=retrieve, claim=lambda *_: None, cancel=cancel)


def _record_f03_process(record: dict[str, Any], control: dict[str, Any], lock: Any, attempt: _Attempt) -> None:
    with lock:
        control["process_record"] = dict(record)
        attempt.f03_process_record = dict(record)


def build_aws_remote_stages(**kwargs: Any):
    """Backward-compatible AWS constructor for the provider-bound stages."""
    return build_provider_remote_stages(provider="aws", **kwargs)
