from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import base64
import json
import math
import re
import shlex
import time
from typing import Callable, Dict, List, Literal, Optional, Sequence
from urllib.parse import urlparse
from pathlib import Path, PurePosixPath

from pydantic import Field, field_validator, model_validator

from .access import AccessFailureEvidence, ConnectionOutput, RemoteActionEvidence, RemoteDeadline, _action, _execute as _run_command, _failure, _identity_references_available, _request as _build_request, _request_failure, _scrub
from .contracts.common import CommandOutcome, IdentityContext, StrictModel
from .contracts.execution import CommandRequest, CommandRunner
from .contracts.artifacts import ArtifactRecord
from .contracts.common import Evidence, StringEvidence, VmRole


def _request(action_id, connection, argv, timeout, action_type="ssh") -> CommandRequest:
    """Keep local request-construction failures inside the action evidence stream."""
    try:
        return _build_request(action_id, connection, argv, timeout, action_type)
    except Exception:
        safe_timeout = timeout if math.isfinite(timeout) and timeout > 0 else 0.001
        return CommandRequest(action_id=action_id, action_type=action_type,
            argv=["scp" if action_type == "scp" else "ssh", "[request-construction-failed]"], cwd=".",
            environment_classification="contains_secret_references", timeout_seconds=safe_timeout,
            redactions=[connection.authentication_reference, connection.host_key_reference])


def _redact_systemd_environment(value: str) -> str:
    sensitive = re.compile(r"password|token|secret|private[_-]?key|authorization|api[_-]?key|access[_-]?key|client[_-]?secret|sig", re.I)
    def redact(match: re.Match[str]) -> str:
        keys = re.findall(r"\b([A-Za-z_][A-Za-z0-9_]*)\s*=", match.group(2))
        return match.group(1) + ("[REDACTED]" if any(sensitive.search(key) for key in keys) else match.group(2))
    return re.sub(r"(?im)^(\s*Environment\s*=)([^\r\n]*)", redact, value)


def _execute(runner: CommandRunner, request: CommandRequest):
    if request.argv and request.argv[-1] == "[request-construction-failed]":
        from datetime import datetime, timezone
        from .contracts.common import CommandOutcome
        from .contracts.execution import CommandResult
        now = datetime.now(timezone.utc)
        return CommandResult(action_id=request.action_id, outcome=CommandOutcome.FAILED, started_at=now,
            finished_at=now, duration_seconds=0, exit_code=1, stdout="",
            stderr="request construction failed: authenticated transport preflight", redactions=request.redactions)
    return _run_command(runner, request)


class SourceBuild(StrictModel):
    tool: Literal["sockperf", "iperf3"]
    source_url: str = Field(min_length=1)
    source_reference: str = Field(min_length=1)
    archive_name: str = Field(min_length=1)
    source_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    observation_patch_path: str | None = None
    observation_patch_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    upstream_commit: str | None = Field(default=None, pattern=r"^[a-f0-9]{40}$")

    @model_validator(mode="after")
    def safe_source(self):
        parsed = urlparse(self.source_url)
        if parsed.scheme != "https" or not parsed.netloc or parsed.username or parsed.password:
            raise ValueError("source URL must be credential-free HTTPS")
        for name, value in (("source_reference", self.source_reference), ("archive_name", self.archive_name)):
            if value.startswith("-") or "/" in value or "\\" in value or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,127}", value):
                raise ValueError(f"{name} must be a safe identifier or basename")
        if (self.observation_patch_path is None) != (self.observation_patch_sha256 is None):
            raise ValueError("observation patch path and digest must be supplied together")
        if self.observation_patch_path is not None and (
            self.observation_patch_path.startswith("/") or ".." in PurePosixPath(self.observation_patch_path).parts
            or "\\" in self.observation_patch_path
        ):
            raise ValueError("observation patch path must be a safe package-relative path")
        pinned = {
            "5ebd327da983225321818c0355db922515e026bd": (
                "tool_patches/sockperf-3.10-acquisition.patch",
                "bfee91183037577a0861c24c27dd9c644134a644ac2edead0ab460f4875ac5fc",
                "a35a1daf310551b9f675af4fb7d95a6a10389fda4c7605d70a21554be0773f8e", "sockperf-"),
            "2acfcfe94e928e74542c9f107e02aa6dd4748a79": (
                "tool_patches/iperf-3.17.1-acquisition.patch",
                "24c05d82c195fcced76e6951e27bc02970e1555727bdbcf75bd59b01b2680bd9",
                "d6b4d2c7b20157c5b7fbd2de66f22bd3428958b5f2e28899151b6e22745886fe", "iperf-"),
        }
        expected_prefix = "sockperf-" if self.tool == "sockperf" else "iperf-"
        pinned_reference = next((commit for commit, values in pinned.items()
                                 if values[3] == expected_prefix and self.source_reference == values[3] + commit), None)
        if pinned_reference is not None and self.upstream_commit != pinned_reference:
            raise ValueError("pinned source reference requires its exact observation source identity")
        if self.upstream_commit in pinned:
            expected_path, expected_digest, expected_source_digest, prefix = pinned[self.upstream_commit]
            if self.observation_patch_path != expected_path or self.observation_patch_sha256 != expected_digest:
                raise ValueError("pinned upstream source requires its exact packaged observation patch identity")
            if self.source_reference != prefix + self.upstream_commit:
                raise ValueError("pinned source archive extraction directory does not match its upstream commit")
            if self.source_sha256 != expected_source_digest:
                raise ValueError("pinned upstream source requires the official archive digest")
        elif self.observation_patch_path is not None:
            raise ValueError("observation patching is supported only for the pinned upstream commits")
        return self


class PrebuiltBundle(StrictModel):
    path: str = Field(min_length=1)
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")

    @field_validator("path")
    @classmethod
    def local_regular_path(cls, value: str) -> str:
        path = Path(value)
        if not path.is_absolute() or ".." in path.parts or any(p.is_symlink() for p in (path, *path.parents)):
            raise ValueError("prebuilt bundle path must be absolute and avoid symlinks and traversal")
        if not path.is_file() or path.stat().st_size > 64 * 1024 * 1024:
            raise ValueError("prebuilt bundle must be a regular file no larger than 64 MiB")
        return str(path)


class BootstrapConfig(StrictModel):
    sources: List[SourceBuild] = Field(min_length=2, max_length=2)
    remote_root: str = Field(min_length=1)
    workspace: str = Field(min_length=1)
    results_workspace: str = "/var/lib/cnb/results"
    install_prefix: str = Field(min_length=1)
    prebuilt_bundle: PrebuiltBundle | None = None
    bootstrap_packages: List[str] = Field(default_factory=lambda: ["build-essential", "autoconf", "automake", "libtool", "pkg-config", "curl", "ca-certificates", "tar", "gzip", "iproute2", "iputils-ping", "netcat-openbsd", "nftables", "python3-venv"])

    @model_validator(mode="after")
    def validate_paths_and_tools(self):
        if {s.tool for s in self.sources} != {"sockperf", "iperf3"}:
            raise ValueError("exactly one Sockperf and one iperf3 source is required")
        for name in ("remote_root", "workspace", "results_workspace", "install_prefix"):
            value = getattr(self, name)
            if not value.startswith("/") or PurePosixPath(value).as_posix() != value or ".." in value.split("/") or any(ord(c) < 32 for c in value):
                raise ValueError(f"{name} must be a normalized absolute path")
            if not re.fullmatch(r"/[A-Za-z0-9._/-]+", value) or any(part in {".", ".."} for part in value.split("/")):
                raise ValueError(f"{name} contains shell-unsafe path characters")
            if name != "remote_root" and not value.startswith(self.remote_root.rstrip("/") + "/"):
                raise ValueError(f"{name} must be under remote_root")
        paths = (self.workspace, self.results_workspace, self.install_prefix)
        for index, first in enumerate(paths):
            if any(first == second or first.startswith(second.rstrip("/") + "/")
                    or second.startswith(first.rstrip("/") + "/") for second in paths[index + 1:]):
                raise ValueError("bootstrap sources, native results and installed tools require separate roots")
        if any(not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9+.-]{0,63}", p) for p in self.bootstrap_packages):
            raise ValueError("bootstrap package names must be simple package identifiers")
        if self.prebuilt_bundle is not None:
            if self.install_prefix != "/var/lib/cnb/install":
                raise ValueError("prebuilt bundle requires the approved /var/lib/cnb/install prefix")
            from .build_bundle import validate_bundle
            validate_bundle(Path(self.prebuilt_bundle.path), self.prebuilt_bundle.sha256, self.sources)
        return self


class BuildObservation(StrictModel):
    role: str
    tool: str
    source_reference: str
    source_sha256: str
    compiler_version: str
    binary_path: str
    binary_version: str
    binary_sha256: str
    capabilities: List[str]
    artifact_id: str | None = None
    upstream_commit: str | None = None
    patch_path: str | None = None
    patch_sha256: str | None = None
    build_configuration: str | None = None
    observation_capability: str | None = None
    observation_semantics: str | None = None
    identity_bytes: str | None = None
    build_origin: Literal["guest-source-build", "controller-prebuilt"] = "guest-source-build"
    origin_artifact_id: str | None = None
    origin_proof_bytes: str | None = None
    prebuilt_bundle_path: str | None = None
    prebuilt_bundle_sha256: str | None = None
    bundle_artifact_id: str | None = None

    @model_validator(mode="after")
    def complete_observation(self):
        if not all((self.source_reference, self.compiler_version.strip(), self.binary_path.startswith("/"), self.binary_version.strip())):
            raise ValueError("build observation must retain actual source/compiler/binary evidence")
        if not re.fullmatch(r"[a-f0-9]{64}", self.source_sha256) or not re.fullmatch(r"[a-f0-9]{64}", self.binary_sha256):
            raise ValueError("source and binary observations require lowercase SHA-256")
        if not set(_required_capabilities(self.tool)) <= set(self.capabilities):
            raise ValueError("build observation is missing required capability evidence")
        observed_fields = (self.upstream_commit, self.patch_path, self.patch_sha256,
                           self.build_configuration, self.observation_capability, self.observation_semantics)
        if any(value is not None for value in observed_fields) and not all(value is not None for value in observed_fields):
            raise ValueError("observation build identity must be complete or unavailable")
        if self.observation_capability is not None:
            expected = "sockperf-3.10-enabled-v1" if self.tool == "sockperf" else "iperf-3.17.1-stats-v1"
            if self.observation_capability != "CNB_ACQ_V1" or self.observation_semantics != expected:
                raise ValueError("observation build capability does not match tool semantics")
            if not re.fullmatch(r"[a-f0-9]{40}", self.upstream_commit or "") or not re.fullmatch(r"[a-f0-9]{64}", self.patch_sha256 or ""):
                raise ValueError("observation build requires pinned upstream commit and patch digest")
            if not self.identity_bytes:
                raise ValueError("observation build requires captured original build identity sidecar bytes")
        if self.build_origin == "controller-prebuilt":
            if (not self.origin_artifact_id or not self.origin_proof_bytes or not self.prebuilt_bundle_path
                    or not self.bundle_artifact_id or not re.fullmatch(r"[a-f0-9]{64}", self.prebuilt_bundle_sha256 or "")):
                raise ValueError("controller-prebuilt build requires origin proof and exact bundle artifact identity")
            try:
                proof = json.loads(self.origin_proof_bytes)
            except (TypeError, json.JSONDecodeError) as exc:
                raise ValueError("controller-prebuilt origin proof must be valid JSON") from exc
            controller = proof.get("controller_receipt", {})
            guest = proof.get("guest_verification", {})
            evidence_text = controller.get("operational_build_evidence_json")
            if (proof.get("schema") != "CNB_PREBUILT_V1" or proof.get("tool") != self.tool
                    or proof.get("role") != self.role or proof.get("binary_sha256") != self.binary_sha256
                    or proof.get("origin") != "controller-prebuilt"
                    or proof.get("bundle_sha256") != self.prebuilt_bundle_sha256
                    or proof.get("bundle_artifact_id") != self.bundle_artifact_id
                    or controller.get("tool") != self.tool or controller.get("source_reference") != self.source_reference
                    or controller.get("source_sha256") != self.source_sha256
                    or controller.get("binary_sha256") != self.binary_sha256
                    or controller.get("upstream_commit") != self.upstream_commit
                    or controller.get("patch_path") != self.patch_path
                    or controller.get("patch_sha256") != self.patch_sha256
                    or not isinstance(evidence_text, str)
                    or hashlib.sha256(evidence_text.encode("utf-8")).hexdigest() != controller.get("build_evidence_sha256")
                    or guest.get("binary_sha256") != self.binary_sha256
                    or guest.get("binary_version") != self.binary_version
                    or guest.get("binary_path") != self.binary_path):
                raise ValueError("controller-prebuilt origin proof does not bind controller, guest and bundle evidence")
        elif any(value is not None for value in (self.origin_artifact_id, self.origin_proof_bytes,
                self.prebuilt_bundle_path, self.prebuilt_bundle_sha256, self.bundle_artifact_id)):
            raise ValueError("guest source builds must not carry controller-prebuilt origin proof")
        return self


def materialize_build_identity_artifacts(root: Path, deployment_id: str,
        builds: List[BuildObservation] | tuple[BuildObservation, ...], *,
        include_controller_bundle: bool = True) -> tuple[ArtifactRecord, ...]:
    """Persist exact remote sidecar bytes captured by the bootstrap command."""
    records: list[ArtifactRecord] = []
    for build in builds:
        if build.identity_bytes is None or build.artifact_id is None:
            continue
        raw = build.identity_bytes.encode("utf-8")
        path = f"metadata/build/{build.role}-{build.tool}.identity"
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists() and target.read_bytes() != raw:
            raise ValueError("build identity sidecar conflicts with existing attempt evidence")
        if not target.exists():
            target.write_bytes(raw)
        role = VmRole(build.role)
        record = ArtifactRecord(artifact_id=build.artifact_id, path=path, kind="build-identity",
            producer=role, unit_id=None, deployment_id=deployment_id, closed=True,
            size_bytes=Evidence[int](value=len(raw)), sha256=StringEvidence(value=hashlib.sha256(raw).hexdigest()),
            retrieval_state="verified")
        record.verify_materialized_file(root)
        records.append(record)
        if build.origin_proof_bytes is not None and build.origin_artifact_id is not None:
            proof_raw = build.origin_proof_bytes.encode("utf-8")
            proof_path = f"metadata/build/{build.role}-{build.tool}.origin.json"
            proof_target = root / proof_path
            proof_target.parent.mkdir(parents=True, exist_ok=True)
            if proof_target.exists() and proof_target.read_bytes() != proof_raw:
                raise ValueError("build origin artifact conflicts with existing attempt evidence")
            if not proof_target.exists():
                proof_target.write_bytes(proof_raw)
            proof_record = ArtifactRecord(artifact_id=build.origin_artifact_id, path=proof_path,
                kind="build-origin", producer=role, unit_id=None, deployment_id=deployment_id,
                closed=True, size_bytes=Evidence[int](value=len(proof_raw)),
                sha256=StringEvidence(value=hashlib.sha256(proof_raw).hexdigest()), retrieval_state="verified")
            proof_record.verify_materialized_file(root)
            records.append(proof_record)
    bundle = next((b for b in builds if b.build_origin == "controller-prebuilt"), None) if include_controller_bundle else None
    if bundle is not None:
        source = Path(bundle.prebuilt_bundle_path or "")
        if (not source.is_absolute() or any(p.is_symlink() for p in (source, *source.parents)) or not source.is_file()
                or hashlib.sha256(source.read_bytes()).hexdigest() != bundle.prebuilt_bundle_sha256):
            raise ValueError("prebuilt bundle changed before raw artifact materialization")
        bundle_path = "metadata/build/controller-prebuilt-tools.tar.gz"
        target = root / bundle_path
        target.parent.mkdir(parents=True, exist_ok=True)
        raw = source.read_bytes()
        if target.exists() and target.read_bytes() != raw:
            raise ValueError("prebuilt bundle conflicts with existing attempt evidence")
        if not target.exists():
            target.write_bytes(raw)
        record = ArtifactRecord(artifact_id=bundle.bundle_artifact_id or "", path=bundle_path,
            kind="controller-prebuilt-bundle", producer="controller", unit_id=None,
            deployment_id=deployment_id, closed=True, size_bytes=Evidence[int](value=len(raw)),
            sha256=StringEvidence(value=hashlib.sha256(raw).hexdigest()), retrieval_state="verified")
        record.verify_materialized_file(root)
        records.append(record)
    return tuple(records)


class ListenerObservation(StrictModel):
    role: str = "vm_b"
    tool: str
    address: str
    protocol: str
    port: int
    unit: str
    binary_path: str
    stdout_path: str
    stderr_path: str
    allowed_source: str
    state: Literal["prepared", "active", "mismatch", "failed"]
    pid: int | None = Field(default=None, gt=1)
    boot_id: str | None = None
    start_ticks: int | None = Field(default=None, gt=0)

    @model_validator(mode="after")
    def process_identity_complete_or_unavailable(self):
        fields = (self.pid, self.boot_id, self.start_ticks)
        if any(value is not None for value in fields) and not all(value is not None for value in fields):
            raise ValueError("listener process identity must be complete or unavailable")
        if self.boot_id is not None and not re.fullmatch(r"[a-f0-9-]{36}", self.boot_id):
            raise ValueError("listener boot ID must be a Linux boot UUID")
        return self


class BootstrapResult(StrictModel):
    succeeded: bool
    identity: IdentityContext
    deployment_id: str
    actions: List[RemoteActionEvidence] = Field(default_factory=list)
    failure: AccessFailureEvidence | None = None
    builds: List[BuildObservation] = Field(default_factory=list)
    listeners: List[ListenerObservation] = Field(default_factory=list)

    @model_validator(mode="after")
    def successful_result_is_complete(self):
        if self.succeeded:
            if len(self.builds) != 4 or {(b.role, b.tool) for b in self.builds} != {(r, t) for r in ("vm_a", "vm_b") for t in ("sockperf", "iperf3")}:
                raise ValueError("successful preparation requires both tools observed on both VMs")
            if len(self.listeners) != 2 or {(x.tool, x.protocol, x.port) for x in self.listeners} != {("sockperf", "udp", 11111), ("iperf3", "tcp", 5201)}:
                raise ValueError("successful preparation requires both intended persistent listeners")
            if any(x.state != "active" for x in self.listeners):
                raise ValueError("successful preparation requires matching active listeners")
            if any(x.address != self.listeners[0].address for x in self.listeners):
                raise ValueError("listeners must share B's private address")
        return self


def _required_capabilities(tool: str) -> List[str]:
    if tool == "sockperf":
        return ["server", "under-load", "-i", "-p", "-m", "--mps", "--reply-every", "--full-rtt", "--no-rdtsc", "--full-log", "-t"]
    return ["-s", "-c", "-B", "-p", "-P", "-t", "-O", "-i", "-l", "-C", "-Z", "-J", "--get-server-output", "--json-stream", "--forceflush"]


def _build_config_prelude(config: BootstrapConfig) -> str:
    spec = shlex.quote(f"./configure --prefix={config.install_prefix}; make -j2")
    # Command substitution removes the terminal newline but retains the complete
    # multiline version banner used by BuildObservation and the sidecar.
    return ("compiler=$(cc --version) || exit 42; "
            f"cfg=$(printf '%s\\n' \"${{CC:-cc}}\" \"$compiler\" {spec} | sha256sum) || exit 42; "
            "set -- $cfg; config_sha=$1; ")


def _capabilities_observed(text: str, tool: str, *, required: List[str] | None = None) -> bool:
    if not text.strip() or "usage" not in text.lower() or "error" in text.lower() or "unknown option" in text.lower():
        return False
    tokens = set(re.findall(r"--[A-Za-z0-9-]+|-[A-Za-z0-9]|[A-Za-z][A-Za-z0-9-]*", text))
    return set(required if required is not None else _required_capabilities(tool)) <= tokens


def _unit_matches(text: str, config_text: str, tool: str, address: str, port: int, prefix: str, stdout_path: str, stderr_path: str,
                  observation_id: str | None = None, *, _failed_predicate: list[str] | None = None) -> bool:
    """Validate the same strict unit identity, optionally naming its first failed check."""
    fields = dict(line.split("=", 1) for line in text.splitlines() if "=" in line)
    match = re.search(r"argv\[\]=(.*?);", fields.get("ExecStart", ""))
    argv = None
    if match:
        try:
            argv = shlex.split(match.group(1))
        except ValueError:
            pass
    binary = f"{prefix}/bin/{tool}"
    expected = [binary, "server", "-i", address, "-p", str(port)] if tool == "sockperf" else [binary, "-s", "-B", address, "-p", str(port), "--json-stream", "--forceflush"]
    pid = fields.get("MainPID", "0")

    def checked(name: str, passed: bool) -> bool:
        if not passed and _failed_predicate is not None:
            _failed_predicate.append(name)
        return passed

    if (not checked("systemctl_show.active_process", fields.get("LoadState") == "loaded"
        and fields.get("ActiveState") == "active" and pid.isdigit() and int(pid) > 0)
        or not checked("systemctl_show.exec_start", argv == expected)
        or not checked("systemctl_show.restart_policy", fields.get("Restart") == "no")
        or not checked("systemctl_show.stdout_mode", fields.get("StandardOutput") == "append")
        or not checked("systemctl_show.stderr_mode", fields.get("StandardError") == "append")
        or not checked("systemctl_cat.log_destinations",
            _unit_log_destinations_match(config_text, stdout_path, stderr_path))):
        return False
    if observation_id is not None:
        expected_environment = f"CNB_ACQUISITION_ID={observation_id}"
        if not checked("systemctl_show.acquisition_environment",
                _unit_environment_value_matches(fields.get("Environment", ""), expected_environment)):
            return False
        if not checked("systemctl_cat.acquisition_environment",
                _unit_config_environment_matches(config_text, expected_environment)):
            return False
    return True


def _unit_match_diagnostic(text: str, config_text: str, tool: str, address: str, port: int, prefix: str,
                           stdout_path: str, stderr_path: str, observation_id: str | None = None) -> dict[str, object]:
    failed: list[str] = []
    matches = _unit_matches(text, config_text, tool, address, port, prefix, stdout_path, stderr_path,
        observation_id, _failed_predicate=failed)
    return {"matches": matches, "first_failed_predicate": failed[0] if failed else None}


def _unit_log_destinations_match(text: str, stdout_path: str, stderr_path: str) -> bool:
    effective = {"StandardOutput": None, "StandardError": None}
    section = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1]
            continue
        if section != "Service" or "=" not in line:
            continue
        key, value = line.split("=", 1)
        if key in effective:
            # systemd's empty assignment resets an inherited setting; the
            # subsequent effective value must still be explicit and exact.
            effective[key] = value or None
    return effective == {"StandardOutput": f"append:{stdout_path}", "StandardError": f"append:{stderr_path}"}


def _unit_environment_value_matches(value: str, expected: str) -> bool:
    return value in {expected, f'"{expected}"'}


def _unit_config_environment_matches(config_text: str, expected: str) -> bool:
    observed = []
    section = None
    for raw in config_text.splitlines():
        line = raw.strip()
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1]
        elif section == "Service" and line.startswith("Environment="):
            observed.append(line.split("=", 1)[1])
    return len(observed) == 1 and _unit_environment_value_matches(observed[0], expected)


def _unit_environment_matches(show_text: str, config_text: str, observation_id: str) -> bool:
    expected = f"CNB_ACQUISITION_ID={observation_id}"
    fields = dict(line.split("=", 1) for line in show_text.splitlines() if "=" in line)
    return (_unit_environment_value_matches(fields.get("Environment", ""), expected)
            and _unit_config_environment_matches(config_text, expected))


def _process_identity_command(unit: str, binary: str) -> list[str]:
    unit_q, binary_q = shlex.quote(unit), shlex.quote(binary)
    script = (f"pid=$(systemctl show --property=MainPID --value {unit_q}) || exit 1; "
              f"case $pid in ''|*[!0-9]*) exit 1;; esac; [ \"$pid\" -gt 0 ] || exit 1; "
              f"actual=$(readlink -f /proc/$pid/exe) || exit 1; [ \"$actual\" = {binary_q} ] || exit 1; "
              "printf '%s\\n' \"$actual\"; sha256sum /proc/$pid/exe; "
              "python3 -c 'import json,pathlib,sys; p=int(sys.argv[1]); s=pathlib.Path(f\"/proc/{p}/stat\").read_text(); f=s[s.rfind(\")\")+2:].split(); "
              "print(json.dumps({\"pid\":p,\"boot_id\":pathlib.Path(\"/proc/sys/kernel/random/boot_id\").read_text().strip(),\"start_ticks\":int(f[19])},sort_keys=True))' \"$pid\"")
    return ["sudo", "sh", "-c", script]


def _process_identity_matches(text: str, binary: str, expected_sha256: str) -> bool:
    lines = text.strip().splitlines()
    return (len(lines) in {2, 3} and lines[0] == binary
            and re.fullmatch(r"[a-f0-9]{64}\s+/proc/[1-9][0-9]*/exe", lines[1]) is not None
            and lines[1].split()[0] == expected_sha256)


def _process_identity_receipt(text: str, binary: str, expected_sha256: str) -> dict[str, Any] | None:
    if not _process_identity_matches(text, binary, expected_sha256):
        return None
    lines = text.strip().splitlines()
    if len(lines) == 2:
        return None
    try:
        record = json.loads(lines[2])
    except (TypeError, ValueError):
        return None
    if (not isinstance(record, dict) or set(record) != {"pid", "boot_id", "start_ticks"}
            or type(record.get("pid")) is not int or record["pid"] <= 1
            or type(record.get("start_ticks")) is not int or record["start_ticks"] <= 0
            or not isinstance(record.get("boot_id"), str)
            or not re.fullmatch(r"[a-f0-9-]{36}", record["boot_id"])):
        return None
    return record


def _acl_matches(text: str, source: str, address: str, chain: str | None = None) -> bool:
    lines = [re.sub(r"\bcounter packets \d+ bytes \d+\b", "", line.strip()).strip() for line in text.splitlines() if line.strip()]
    table_lines = [line for line in lines if re.fullmatch(r"table inet cnb_f02r \{", line)]
    chain_lines = [line for line in lines if re.fullmatch(r"chain [A-Za-z0-9_]+ \{", line)]
    if len(table_lines) != 1 or len(chain_lines) != 1:
        return False
    actual_chain = chain_lines[0].split()[1]
    if chain is not None and actual_chain != chain:
        return False
    start = lines.index(chain_lines[0]) + 1
    try:
        end = lines.index("}", start)
    except ValueError:
        return False
    body = [" ".join(line.split()) for line in lines[start:end]]
    headers = [line for line in body if re.fullmatch(r"type filter hook input priority -?\d+; policy accept;", line)]
    rules = [line for line in body if line not in headers]
    source_forms = {source, f"{source}/32"}
    expected_rules = [
        next((f"ip saddr {host} ip daddr {address} udp dport 11111 accept" for host in source_forms if f"ip saddr {host} ip daddr {address} udp dport 11111 accept" in rules), ""),
        f"ip daddr {address} udp dport 11111 drop",
        next((f"ip saddr {host} ip daddr {address} tcp dport 5201 accept" for host in source_forms if f"ip saddr {host} ip daddr {address} tcp dport 5201 accept" in rules), ""),
        f"ip daddr {address} tcp dport 5201 drop",
    ]
    return len(headers) == 1 and all(expected_rules) and rules == expected_rules and lines[end + 1:] == ["}"]


def _recipe(source: SourceBuild, config: BootstrapConfig) -> List[List[str]]:
    archive = f"{config.workspace}/{source.archive_name}"
    source_dir = f"{config.workspace}/{source.source_reference}"
    prefix = config.install_prefix
    source_dir_q, prefix_q = shlex.quote(source_dir), shlex.quote(prefix)
    binary = f"{prefix}/bin/{source.tool}"
    marker = f"{prefix}/.f02r-{source.tool}.identity"
    marker_q, binary_q = shlex.quote(marker), shlex.quote(binary)
    ref_q, digest_q = shlex.quote(source.source_reference), shlex.quote(source.source_sha256)
    build = "./autogen.sh && " if source.tool == "sockperf" else ""
    patch_clause = ""
    cache_patch = "legacy"
    if source.observation_patch_path is not None:
        patch_path = Path(__file__).parent / source.observation_patch_path
        patch_bytes = patch_path.read_bytes()
        patch_digest = hashlib.sha256(patch_bytes).hexdigest()
        if patch_digest != source.observation_patch_sha256:
            raise ValueError("packaged observation patch digest does not match requested identity")
        patch_q = shlex.quote(f"{config.workspace}/{source.tool}.acquisition.patch")
        encoded = base64.b64encode(patch_bytes).decode("ascii")
        patch_clause = (f"printf '%s' {shlex.quote(encoded)} | base64 -d > {patch_q} && "
                        f"printf '%s  %s\\n' {shlex.quote(patch_digest)} {patch_q} | sha256sum -c - && "
                        f"cd {source_dir_q} && patch --batch --fuzz=0 -p1 < {patch_q} && ")
        cache_patch = patch_digest
    patch_q = shlex.quote(f"{config.workspace}/{source.tool}.acquisition.patch")
    cache_q = shlex.quote(cache_patch)
    build_script = (_build_config_prelude(config) +
                    f"if [ -f {marker_q} ]; then IFS=' ' read -r old_ref old_sha old_patch old_config old_bin < {marker_q}; "
                    f"current=$(sha256sum {binary_q}) || exit 42; set -- $current; "
                    f"[ \"$old_ref\" = {ref_q} ] && [ \"$old_sha\" = {digest_q} ] && [ \"$old_patch\" = {cache_q} ] && [ \"$old_config\" = \"$config_sha\" ] && [ \"$old_bin\" = \"$1\" ] || exit 42; exit 0; fi; "
                    f"[ ! -e {binary_q} ] || exit 43; {patch_clause}cd {source_dir_q} && {build}./configure --prefix={prefix_q} && make -j2 && make install && "
                    f"current=$(sha256sum {binary_q}) && set -- $current && printf '%s %s %s %s %s\\n' {ref_q} {digest_q} {cache_q} \"$config_sha\" \"$1\" > {marker_q}")
    commands = [
        ["sudo", "apt-get", "install", "-y", *config.bootstrap_packages],
        ["curl", "--fail", "--location", "--silent", "--show-error", "--output", archive, source.source_url],
        ["sha256sum", archive],
        ["tar", "-xf", archive, "-C", config.workspace],
        ["sh", "-c", build_script],
        ["cc", "--version"],
        [f"{prefix}/bin/{source.tool}", "--version"],
        ["sha256sum", f"{prefix}/bin/{source.tool}"],
    ]
    commands.append([f"{prefix}/bin/{source.tool}", "--help"])
    if source.tool == "sockperf":
        commands.extend([[f"{prefix}/bin/sockperf", "server", "--help"],
                         [f"{prefix}/bin/sockperf", "under-load", "--help"]])
    if source.observation_patch_path is not None:
        commands.append(["sh", "-c", f"grep -a -F 'CNB_ACQ_V1' {binary_q} >/dev/null && printf CNB_ACQ_V1"])
        identity_plain = f"{prefix}/.f02r-{source.tool}.build-identity"
        identity_path = shlex.quote(identity_plain)
        identity_tmp = identity_plain + ".$$.tmp"
        # Keep this description byte-for-byte aligned with BuildObservation's
        # captured config; shell-expand only the observed compiler version.
        build_config_prefix = "CC=${CC:-cc}; compiler="
        build_config_suffix = f"; ./configure --prefix={prefix}; make -j2"
        config_prelude = _build_config_prelude(config)
        identity_script = (config_prelude +
            f"binary_version=$(\"{binary}\" --version) || exit 42; "
            f"binary_hash=$(sha256sum {binary_q}) || exit 42; set -- $binary_hash; binary_sha=$1; "
            "compiler_b64=$(printf '%s' \"$compiler\" | base64 -w0) || exit 42; "
            "version_b64=$(printf '%s' \"$binary_version\" | base64 -w0) || exit 42; "
            f"config_b64=$(printf '%s%s%s' {shlex.quote(build_config_prefix)} \"$compiler\" {shlex.quote(build_config_suffix)} | base64 -w0) || exit 42; "
            f"printf '%s\\n' 'CNB_BUILD_V1' 'tool={source.tool}' 'source_reference={source.source_reference}' "
            f"'source_sha256={source.source_sha256}' 'upstream_commit={source.upstream_commit or ''}' "
            f"'patch_path={source.observation_patch_path}' 'patch_sha256={source.observation_patch_sha256}' "
            "\"compiler_version_b64=$compiler_b64\" \"build_configuration_b64=$config_b64\" "
            f"'binary_path={binary}' \"binary_version_b64=$version_b64\" \"binary_sha256=$binary_sha\" "
            f"'observation_capability=CNB_ACQ_V1' 'observation_semantics={'sockperf-3.10-enabled-v1' if source.tool == 'sockperf' else 'iperf-3.17.1-stats-v1'}' "
            f"'capabilities={','.join(_required_capabilities(source.tool))}' > {identity_tmp} && "
            f"if [ -f {identity_path} ]; then cmp -s {identity_tmp} {identity_path} || exit 43; rm {identity_tmp}; "
            f"else mv {identity_tmp} {identity_path}; fi && cat {identity_path}")
        commands.append(["sh", "-c", identity_script])
    return commands


def _identity_preflight_script(source: SourceBuild, config: BootstrapConfig) -> str:
    binary = shlex.quote(f"{config.install_prefix}/bin/{source.tool}")
    marker = shlex.quote(f"{config.install_prefix}/.f02r-{source.tool}.identity")
    reference, digest = shlex.quote(source.source_reference), shlex.quote(source.source_sha256)
    patch_digest = shlex.quote(source.observation_patch_sha256 or "legacy")
    return (_build_config_prelude(config) +
            f"if [ ! -e {marker} ]; then [ ! -e {binary} ] || exit 43; printf 'missing\\n'; exit 0; fi; "
            f"IFS=' ' read -r old_ref old_sha old_patch old_config old_bin < {marker}; current=$(sha256sum {binary}) || exit 42; set -- $current; "
            f"[ \"$old_ref\" = {reference} ] && [ \"$old_sha\" = {digest} ] && [ \"$old_patch\" = {patch_digest} ] && [ \"$old_config\" = \"$config_sha\" ] && [ \"$old_bin\" = \"$1\" ] || exit 42; printf 'matching\\n'")


def _sha256sum_output(text: str, expected_path: str) -> str | None:
    lines = text.strip().splitlines()
    if len(lines) != 1:
        return None
    match = re.fullmatch(r"([a-f0-9]{64})\s+\*?(.+)", lines[0].strip())
    return match.group(1) if match and match.group(2) == expected_path else None


def _parse_build_identity(text: str, source: SourceBuild) -> dict[str, str]:
    lines = text.splitlines()
    if not lines or lines[0] != "CNB_BUILD_V1":
        raise ValueError("remote build identity sidecar is missing its format marker")
    fields: dict[str, str] = {}
    for line in lines[1:]:
        key, sep, value = line.partition("=")
        if not sep or key in fields:
            raise ValueError("remote build identity sidecar has malformed or duplicate fields")
        fields[key] = value
    required = {"tool", "source_reference", "source_sha256", "upstream_commit", "patch_path",
        "patch_sha256", "compiler_version_b64", "build_configuration_b64", "binary_path",
        "binary_version_b64", "binary_sha256", "observation_capability", "observation_semantics", "capabilities"}
    if fields.keys() != required:
        raise ValueError("remote build identity sidecar fields are incomplete or unexpected")
    for key, expected in (("tool", source.tool), ("source_reference", source.source_reference),
            ("source_sha256", source.source_sha256), ("upstream_commit", source.upstream_commit or ""),
            ("patch_path", source.observation_patch_path or ""),
            ("patch_sha256", source.observation_patch_sha256 or ""),
            ("observation_capability", "CNB_ACQ_V1")):
        if fields[key] != expected:
            raise ValueError(f"remote build identity sidecar {key} does not match requested build")
    for key in ("compiler_version_b64", "build_configuration_b64", "binary_version_b64"):
        try:
            fields[key + "_decoded"] = base64.b64decode(fields[key], validate=True).decode("utf-8")
        except (ValueError, UnicodeDecodeError) as exc:
            raise ValueError(f"remote build identity sidecar {key} is invalid") from exc
    if not re.fullmatch(r"/[^\n]+/bin/" + re.escape(source.tool), fields["binary_path"]):
        raise ValueError("remote build identity sidecar executable path is invalid")
    if not re.fullmatch(r"[a-f0-9]{64}", fields["binary_sha256"]):
        raise ValueError("remote build identity sidecar binary digest is invalid")
    return fields


def _compiler_identity_observed(text: str) -> bool:
    value = text.strip()
    if not value or re.search(r"(?i)\b(error|not found|unknown option)\b", value):
        return False
    identified = re.search(r"(?im)^(?:gcc|g\+\+|clang|Apple clang|cc\s*\()", value) is not None
    versioned = re.search(r"\b\d+(?:\.\d+){1,3}\b", value) is not None
    return identified and versioned


def _canonical_version_text(text: str) -> str:
    """Use the complete banner, removing only command-output framing whitespace."""
    return text.strip()


def _sha256sum_output(text: str, expected_path: str) -> str | None:
    lines = text.strip().splitlines()
    if len(lines) != 1:
        return None
    match = re.fullmatch(r"([a-f0-9]{64})\s+\*?(.+)", lines[0].strip())
    return match.group(1) if match and match.group(2) == expected_path else None


def render_commands(config: BootstrapConfig, role: str) -> List[List[str]]:
    commands: List[List[str]] = [["cloud-init", "status", "--wait", "--format", "json"]]
    for source in config.sources:
        commands.extend(_recipe(source, config))
    return commands


def _cloud_init_status(stdout: str) -> str | None:
    """Validate cloud-init's JSON envelope and bounded recoverable diagnostics."""
    if not isinstance(stdout, str) or len(stdout.encode("utf-8")) > 131072:
        return None
    try:
        parsed = json.loads(stdout)
    except (TypeError, ValueError, RecursionError):
        return None
    required = {"datasource", "boot_status_code", "status", "extended_status",
        "detail", "errors", "recoverable_errors", "last_update"}
    enabled_codes = {"enabled-by-generator", "enabled-by-kernel-command-line", "enabled-by-sysvinit"}
    if (not isinstance(parsed, dict) or not required.issubset(parsed) or
        parsed["status"] != "done" or not isinstance(parsed["boot_status_code"], str) or
        parsed["boot_status_code"] not in enabled_codes or
        not isinstance(parsed["extended_status"], str) or
        not isinstance(parsed["last_update"], str) or not parsed["last_update"] or
        not isinstance(parsed["detail"], str) or not parsed["detail"] or
        (parsed["datasource"] is not None and not isinstance(parsed["datasource"], str)) or
        not isinstance(parsed["errors"], list) or len(parsed["errors"]) > 32 or
        any(not isinstance(item, str) or not item or len(item) > 512 for item in parsed["errors"]) or
        not isinstance(parsed["recoverable_errors"], dict) or len(parsed["recoverable_errors"]) > 16):
        return None
    def valid_recoverables(value: Any) -> bool:
        return (isinstance(value, dict) and len(value) <= 16 and
            all(isinstance(key, str) and key and len(key) <= 128 and
                isinstance(items, list) and items and len(items) <= 16 and
                all(isinstance(item, str) and item and len(item) <= 512 for item in items)
                for key, items in value.items()))

    recoverable = parsed["recoverable_errors"]
    if not valid_recoverables(recoverable):
        return None
    stage_errors = []
    stage_recoverable: dict[str, list[str]] = {}
    stage_fields = [(key, value) for key, value in parsed.items() if key not in required]
    if len(stage_fields) > 32:
        return None
    for key, value in stage_fields:
        if key == "stage":
            if value is not None:
                return None
            continue
        if not isinstance(key, str) or not key or not isinstance(value, dict):
            return None
        errors = value.get("errors", [])
        stage_warnings = value.get("recoverable_errors", {})
        if (not isinstance(errors, list) or len(errors) > 32 or
            any(not isinstance(item, str) or not item or len(item) > 512 for item in errors) or
            not valid_recoverables(stage_warnings)):
            return None
        stage_errors.extend(errors)
        for name, items in stage_warnings.items():
            stage_recoverable.setdefault(name, []).extend(items)
    if (stage_errors != parsed["errors"] or stage_recoverable != recoverable or parsed["errors"] or
        sum(len(key) + sum(len(item) for item in items)
            for key, items in recoverable.items()) > 8192):
        return None
    if not recoverable and parsed["extended_status"] == "done":
        return "complete"
    if recoverable and parsed["extended_status"] == "degraded done":
        return "recoverable"
    return None


def _cloud_init_status_accepted(stdout: str, result: Any) -> bool:
    status = _cloud_init_status(stdout)
    return ((status == "complete" and result.outcome == CommandOutcome.SUCCEEDED and result.exit_code == 0) or
        (status == "recoverable" and result.outcome == CommandOutcome.FAILED and result.exit_code == 2))


def _failure_result(connection, actions, vm, request, result, category, message, builds, listeners):
    if result.outcome == CommandOutcome.INTERRUPTED:
        category, message = "command_interrupted", "remote preparation command was interrupted"
    elif "request construction failed" in result.stderr:
        category, message = "transport_preflight_failed", "authenticated remote request could not be constructed"
    return BootstrapResult(succeeded=False, identity=connection.identity, deployment_id=connection.deployment_id,
                           actions=actions, failure=_failure("bootstrap", vm, category, result, message, request), builds=builds, listeners=listeners)


def _prepare_prebuilt_role(connection, vm, role, config, runner, deadline, clock, actions, builds, listeners):
    """Transfer once and verify both controller-built binaries on this VM."""
    bundle = config.prebuilt_bundle
    if bundle is None:
        return None
    remaining = deadline.remaining(clock, readiness=True)
    if remaining <= 0:
        return BootstrapResult(succeeded=False, identity=connection.identity, deployment_id=connection.deployment_id,
            actions=actions, failure=AccessFailureEvidence(stage="bootstrap", role=role,
                category="readiness_deadline_exhausted", message="bundle setup exceeded readiness allowance",
                occurred_at=datetime.now(timezone.utc)), builds=builds, listeners=listeners)
    aid = f"f02r-{role}-prebuilt-packages"
    command_timeout = min(connection.timeouts.command_seconds, remaining)
    package_script = _prebuilt_package_setup_script(config.bootstrap_packages, command_timeout)
    encoded_script = f"exec(bytes.fromhex('{package_script.encode().hex()}'))"
    argv = ["sudo", "python3", "-u", "-c", encoded_script]
    req = _request(aid, vm, argv, command_timeout)
    result = _execute(runner, req); actions.append(_action(aid, "ssh", vm, req, result))
    if result.outcome != CommandOutcome.SUCCEEDED:
        return _failure_result(connection, actions, vm, req, result, "prebuilt_package_setup_failed",
            "approved guest runtime prerequisites could not be prepared", builds, listeners)
    bundle_path = f"{config.workspace}/prebuilt-{bundle.sha256}.tar.gz"
    parents = set()
    for target in (config.workspace, config.results_workspace, config.install_prefix):
        p = PurePosixPath(target)
        while p.as_posix() != "/":
            parents.add(p.as_posix()); p = p.parent
    symlink_guard = " && ".join(f"test ! -L {shlex.quote(path)}" for path in sorted(parents, key=len))
    setup = (f"{symlink_guard} && sudo install -d -o \"$(id -un)\" -g \"$(id -gn)\" -m 0750 "
        f"{shlex.quote(config.workspace)} {shlex.quote(config.results_workspace)} {shlex.quote(config.install_prefix)} && "
        f"test ! -e {shlex.quote(bundle_path)} && test ! -L {shlex.quote(bundle_path)}")
    remaining = deadline.remaining(clock, readiness=True)
    req = _request(f"f02r-{role}-prebuilt-workspace", vm, ["sh", "-c", setup],
        min(connection.timeouts.command_seconds, remaining))
    result = _execute(runner, req); actions.append(_action(req.action_id, "ssh", vm, req, result))
    if result.outcome != CommandOutcome.SUCCEEDED:
        return _failure_result(connection, actions, vm, req, result, "prebuilt_workspace_conflict",
            "bundle workspace or target paths contain conflicting state", builds, listeners)
    for source in config.sources:
        remaining = deadline.remaining(clock, readiness=True)
        req = _request(f"f02r-{role}-{source.tool}-bundle-identity-preflight", vm,
            ["sh", "-c", _identity_preflight_script(source, config)],
            min(connection.timeouts.command_seconds, remaining))
        result = _execute(runner, req); actions.append(_action(req.action_id, "ssh", vm, req, result))
        if result.outcome != CommandOutcome.SUCCEEDED or result.stdout.strip() != "missing":
            return _failure_result(connection, actions, vm, req, result, "prebuilt_cache_conflict",
                "pre-existing source/build/origin cache state conflicts with explicit bundle selection", builds, listeners)
    remaining = deadline.remaining(clock, readiness=True)
    if remaining <= 0:
        return BootstrapResult(succeeded=False, identity=connection.identity, deployment_id=connection.deployment_id,
            actions=actions, failure=AccessFailureEvidence(stage="bootstrap", role=role,
                category="readiness_deadline_exhausted", message="bundle transfer exceeded readiness allowance",
                occurred_at=datetime.now(timezone.utc)), builds=builds, listeners=listeners)
    try:
        # Re-hash and re-parse the actual local input immediately before each role upload.
        from .build_bundle import validate_bundle
        validate_bundle(Path(bundle.path), bundle.sha256, config.sources)
    except Exception as exc:
        req, failed = _request_failure(f"f02r-{role}-prebuilt-local-recheck", vm,
            connection.timeouts.command_seconds, exc)
        actions.append(_action(req.action_id, "ssh", vm, req, failed))
        return _failure_result(connection, actions, vm, req, failed, "prebuilt_bundle_local_changed",
            "bundle failed its immediate pre-upload hash and provenance recheck", builds, listeners)
    remaining = deadline.remaining(clock, readiness=True)
    if remaining <= 0:
        return BootstrapResult(succeeded=False, identity=connection.identity, deployment_id=connection.deployment_id,
            actions=actions, failure=AccessFailureEvidence(stage="bootstrap", role=role,
                category="readiness_deadline_exhausted", message="bundle validation consumed the remaining upload allowance",
                occurred_at=datetime.now(timezone.utc)), builds=builds, listeners=listeners)
    req = _request(f"f02r-{role}-prebuilt-transfer", vm,
        [bundle.path, f"{vm.user}@{vm.host}:{bundle_path}"],
        min(connection.timeouts.transfer_seconds, remaining), action_type="scp")
    result = _execute(runner, req); actions.append(_action(req.action_id, "scp", vm, req, result))
    if result.outcome != CommandOutcome.SUCCEEDED:
        return _failure_result(connection, actions, vm, req, result, "prebuilt_bundle_transfer_failed",
            "approved bundle transfer failed", builds, listeners)
    remaining = deadline.remaining(clock, readiness=True)
    if remaining <= 0:
        return BootstrapResult(succeeded=False, identity=connection.identity, deployment_id=connection.deployment_id,
            actions=actions, failure=AccessFailureEvidence(stage="bootstrap", role=role,
                category="readiness_deadline_exhausted", message="bundle verification exceeded readiness allowance",
                occurred_at=datetime.now(timezone.utc)), builds=builds, listeners=listeners)
    from .build_bundle import linux_installer_script
    caps = {source.tool: _required_capabilities(source.tool) for source in config.sources}
    pins = {source.tool: {"source_reference": source.source_reference,
        "source_sha256": source.source_sha256, "upstream_commit": source.upstream_commit,
        "patch_path": source.observation_patch_path, "patch_sha256": source.observation_patch_sha256}
        for source in config.sources}
    script = linux_installer_script(bundle_path, bundle.sha256, config.install_prefix, role, caps, pins)
    encoded_script = f"exec(bytes.fromhex('{script.encode().hex()}'))"
    req = _request(f"f02r-{role}-prebuilt-verify-install", vm, ["python3", "-c", encoded_script],
        min(connection.timeouts.command_seconds, remaining))
    result = _execute(runner, req); actions.append(_action(req.action_id, "ssh", vm, req, result))
    if result.outcome != CommandOutcome.SUCCEEDED:
        return _failure_result(connection, actions, vm, req, result, "prebuilt_bundle_verification_failed",
            "bundle bytes or guest tool compatibility failed independent verification", builds, listeners)
    try:
        output = json.loads(result.stdout)
        if set(output) != {"sockperf", "iperf3"}:
            raise ValueError("installer output did not include both tools")
        for tool in ("sockperf", "iperf3"):
            source, observed = next(s for s in config.sources if s.tool == tool), output[tool]
            version = _canonical_version_text(observed["binary_version"])
            help_outputs = observed.get("help_outputs", {})
            capability_text = "\n".join([help_outputs.get("main", ""), *help_outputs.get("modes", {}).values()])
            if not _capabilities_observed(capability_text, tool):
                raise ValueError(f"{tool} installer capability receipt is incomplete")
            identity = observed["identity_bytes"]
            parsed = _parse_build_identity(identity, source)
            if (parsed["binary_sha256"] != observed["binary_sha256"]
                    or _canonical_version_text(parsed["binary_version_b64_decoded"]) != version):
                raise ValueError(f"{tool} V1 identity does not match guest verification")
            origin_bytes = observed["origin_proof_bytes"]
            origin = json.loads(origin_bytes)
            if (origin.get("schema") != "CNB_PREBUILT_V1" or origin.get("role") != role
                    or origin.get("tool") != tool or origin.get("binary_sha256") != observed["binary_sha256"]
                    or origin.get("bundle_sha256") != bundle.sha256):
                raise ValueError(f"{tool} origin proof does not bind the role, bundle and installed bytes")
            builds.append(BuildObservation(role=role, tool=tool, source_reference=source.source_reference,
                source_sha256=source.source_sha256, compiler_version=parsed["compiler_version_b64_decoded"],
                binary_path=observed["binary_path"], binary_version=version,
                binary_sha256=observed["binary_sha256"], capabilities=_required_capabilities(tool),
                artifact_id=f"f02r-{role}-{tool}-build", upstream_commit=source.upstream_commit,
                patch_path=source.observation_patch_path, patch_sha256=source.observation_patch_sha256,
                build_configuration=parsed["build_configuration_b64_decoded"],
                observation_capability="CNB_ACQ_V1",
                observation_semantics="sockperf-3.10-enabled-v1" if tool == "sockperf" else "iperf-3.17.1-stats-v1",
                identity_bytes=identity, build_origin="controller-prebuilt",
                origin_artifact_id=f"f02r-{role}-{tool}-origin", origin_proof_bytes=origin_bytes,
                prebuilt_bundle_path=bundle.path, prebuilt_bundle_sha256=bundle.sha256,
                bundle_artifact_id="f02r-controller-prebuilt-bundle"))
    except Exception as exc:
        req, failed = _request_failure(f"f02r-{role}-prebuilt-output", vm,
            connection.timeouts.command_seconds, exc)
        actions.append(_action(req.action_id, "ssh", vm, req, failed))
        return _failure_result(connection, actions, vm, req, failed, "prebuilt_bundle_receipt_invalid",
            "guest bundle receipt could not be tied to the approved origin and installed binary", builds, listeners)
    return None


def _prebuilt_package_setup_script(packages: Sequence[str], command_timeout: float) -> str:
    """Bound apt acquisition and retain small, sanitized diagnostics on failure."""
    package_json = json.dumps(list(packages))
    timeout_literal = repr(float(command_timeout))
    diagnostic_program = r'''import json, os, pathlib, re, socket
rows = set()
def accept(uri, suites):
    try:
        from urllib.parse import urlsplit
        parsed = urlsplit(uri)
        host = (parsed.hostname or "").lower()
        if parsed.scheme not in ("http", "https") or parsed.username or parsed.password:
            return
        if host != "ubuntu.com" and not host.endswith(".ubuntu.com"):
            return
        if not re.fullmatch(r"[a-z0-9.-]{1,253}", host):
            return
        for suite in suites.split():
            if len(rows) >= 32:
                return
            if re.fullmatch(r"[A-Za-z0-9_.+-]{1,64}", suite):
                rows.add((host, suite))
    except Exception:
        return
for path in (pathlib.Path("/etc/apt/sources.list"), pathlib.Path("/etc/apt/sources.list.d/ubuntu.sources")):
    try:
        fd = os.open(str(path), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(fd, "r", errors="replace") as source_file:
            text = source_file.read(65536)
        if path.name == "ubuntu.sources":
            for stanza in re.split(r"\n\s*\n", text):
                fields = {}
                for line in stanza.splitlines():
                    match = re.match(r"^(URIs|Suites):\s*(.*)$", line)
                    if match:
                        fields[match.group(1)] = match.group(2).split()
                for uri in fields.get("URIs", []):
                    accept(uri, " ".join(fields.get("Suites", [])))
        else:
            for line in text.splitlines():
                match = re.match(r"^\s*deb(?:-src)?\s+(?:\[[^]]*\]\s+)?(\S+)\s+(\S+)", line)
                if match:
                    accept(match.group(1), match.group(2))
    except Exception:
        continue
safe_rows = [host + "=" + suite for host, suite in sorted(rows)[:32]]
print("CNB_APT_SOURCES=" + ",".join(safe_rows))
try:
    addresses = socket.getaddrinfo("security.ubuntu.com", 80, type=socket.SOCK_STREAM)
    print("CNB_SECURITY_ENDPOINT_DNS=ok address_count=" + str(len(addresses)))
    first = addresses[0]
    connection = socket.socket(first[0], first[1], first[2])
    connection.settimeout(0.7)
    connection.connect(first[4])
    print("CNB_SECURITY_ENDPOINT_FIRST_ADDRESS_CONNECT=ok family=" + str(first[0]))
    connection.close()
except Exception as exc:
    print("CNB_SECURITY_ENDPOINT_OBSERVATION_ERROR=" + type(exc).__name__)
'''
    return f'''import json, os, re, subprocess, sys, time
PACKAGES = json.loads({package_json!r})
OUTER_TIMEOUT = {timeout_literal}
DIAGNOSTIC_PROGRAM = {diagnostic_program!r}
APT_OPTIONS = ["-o", "Acquire::Retries=0", "-o", "Acquire::http::Timeout=8",
               "-o", "Acquire::https::Timeout=8"]
UPDATE_OPTIONS = APT_OPTIONS + ["-o", "APT::Update::Error-Mode=any"]
def emit_output(value):
    text = value.decode("utf-8", "replace") if isinstance(value, bytes) else (value or "")
    text = re.sub(r"(?i)(https?://)[^/@\\s]+@", r"\\1[redacted]@", text)
    if len(text) > 12000:
        text = "[output truncated]\\n" + text[-12000:]
    if text:
        print(text, end="" if text.endswith("\\n") else "\\n")
def say(value):
    try:
        print(value, flush=True)
    except Exception:
        pass
def diagnostics(command_deadline):
    def emit_diagnostic(value):
        text = value.decode("utf-8", "replace") if isinstance(value, bytes) else (value or "")
        safe = re.sub(r"[^A-Za-z0-9_= .,:+/-]", "?", text)[:1600]
        if safe:
            say(safe.replace("\\n", " | "))
    try:
        remaining = command_deadline - time.monotonic()
        if remaining <= 0:
            say("CNB_DIAGNOSTICS_SKIPPED=command_budget_exhausted")
            return
        result = subprocess.run([sys.executable, "-u", "-c", DIAGNOSTIC_PROGRAM],
                                text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                timeout=min(2.7, remaining), check=False)
        say("CNB_SECURITY_ENDPOINT_OBSERVATION_SCOPE=first-address-only")
        emit_diagnostic(result.stdout)
        if result.returncode != 0:
            say("CNB_DIAGNOSTIC_PROCESS_EXIT=" + str(result.returncode))
    except subprocess.TimeoutExpired as exc:
        say("CNB_SECURITY_ENDPOINT_OBSERVATION_SCOPE=first-address-only")
        emit_diagnostic(exc.stdout)
        say("CNB_DIAGNOSTICS_ERROR=TimeoutExpired")
    except Exception as exc:
        say("CNB_DIAGNOSTICS_ERROR=" + type(exc).__name__)
def best_effort_diagnostics(command_deadline):
    try:
        diagnostics(command_deadline)
    except Exception as exc:
        say("CNB_DIAGNOSTICS_ERROR=" + type(exc).__name__)
def run_stage(stage, args, deadline):
    command = ["apt-get", *args]
    say("CNB_APT_STAGE=" + stage + " COMMAND=" + json.dumps(command, separators=(",", ":")))
    left = deadline - time.monotonic()
    if left <= 0:
        return 124, "[stage budget exhausted]"
    try:
        completed = subprocess.run(command, text=True, stdout=subprocess.PIPE,
                                   stderr=subprocess.STDOUT, timeout=left, check=False)
        return completed.returncode, completed.stdout
    except KeyboardInterrupt:
        return 130, "[apt stage interrupted]"
    except subprocess.TimeoutExpired as exc:
        return 124, (exc.stdout or b"") + (exc.stderr or b"") + b"\\n[apt stage timed out]\\n"
    except Exception as exc:
        return 127, "[apt invocation failed: " + type(exc).__name__ + "]"
def prerequisites_already_installed(deadline):
    if not PACKAGES:
        say("CNB_APT_PREREQUISITES=none-requested")
        return True, 0
    command = ["dpkg-query", "--show", "--showformat=${{Status}}\\\\n", "--", *PACKAGES]
    say("CNB_APT_STAGE=prerequisite_check COMMAND=" + json.dumps(command, separators=(",", ":")))
    left = deadline - time.monotonic()
    if left <= 0:
        return False, 124
    try:
        completed = subprocess.run(command, text=True, stdout=subprocess.PIPE,
                                   stderr=subprocess.STDOUT, timeout=left, check=False)
    except KeyboardInterrupt:
        return False, 130
    except subprocess.TimeoutExpired:
        return False, 124
    except Exception:
        return False, 127
    states = (completed.stdout or "").splitlines()
    installed = (completed.returncode == 0 and len(states) == len(PACKAGES)
                 and all(state == "install ok installed" for state in states))
    if installed:
        say("CNB_APT_PREREQUISITES=already-installed")
        return True, 0
    if completed.returncode not in (0, 1):
        return False, completed.returncode
    say("CNB_APT_PREREQUISITES=acquisition-required-or-unverified")
    return False, None
def cached_candidates_available(deadline):
    if not PACKAGES:
        return True, None
    command = ["apt-cache", "policy", *PACKAGES]
    say("CNB_APT_STAGE=cached_metadata_check COMMAND=" + json.dumps(command, separators=(",", ":")))
    left = deadline - time.monotonic()
    if left <= 0:
        return False, None
    try:
        completed = subprocess.run(command, text=True, stdout=subprocess.PIPE,
                                   stderr=subprocess.STDOUT, timeout=left, check=False,
                                   env={{**os.environ, "LC_ALL": "C"}})
    except Exception:
        return False, None
    if completed.returncode != 0:
        return False, None
    candidates = {{}}
    seen_packages = set()
    current = None
    for line in (completed.stdout or "").splitlines():
        if line and not line[0].isspace() and line.endswith(":"):
            current = line[:-1]
            if current in PACKAGES:
                if current in seen_packages:
                    return False, None
                seen_packages.add(current)
            continue
        if current in PACKAGES:
            match = re.fullmatch(r"\\s+Candidate:\\s+(\\S+)", line)
            if match:
                if current in candidates:
                    return False, None
                candidates[current] = match.group(1)
    return (len(seen_packages) == len(PACKAGES) and len(candidates) == len(PACKAGES)
            and all(value != "(none)" for value in candidates.values())), None
def verify_installed_after_install(deadline):
    installed, code = prerequisites_already_installed(deadline)
    if installed:
        return 0
    return code if code is not None else 1
def install_from_cached_metadata(deadline):
    code, output = run_stage("cached_install", [*APT_OPTIONS, "install", "-y", *PACKAGES], deadline)
    try:
        emit_output(output)
    except Exception:
        pass
    if code == 0:
        verify_code = verify_installed_after_install(deadline)
        if verify_code != 0:
            say("CNB_APT_RESULT=stage:post_install_verification exit=" + str(verify_code))
        return verify_code, False
    text = output.decode("utf-8", "replace") if isinstance(output, bytes) else (output or "")
    errors = [line.strip() for line in text.splitlines() if re.match(r"(?i)^\\s*E:", line)]
    fatal_trust_error = re.search(
        r"(?i)hash sum mismatch|no_pubkey|badsig|expkeysig|unauthenticated|not signed|signature verification failed|signatures? could not be verified",
        text)
    recognized_errors = [
        re.fullmatch(r"(?i)E:\\s*Unable to locate package\\s+[A-Za-z0-9][A-Za-z0-9+.-]{{0,63}}", line)
        or re.fullmatch(r"(?i)E:\\s*Package '[A-Za-z0-9][A-Za-z0-9+.-]{{0,63}}' has no installation candidate", line)
        or re.fullmatch(r"(?i)E:\\s*Failed to fetch https?://\\S+ 404 Not Found(?: \\[IP: [A-Fa-f0-9:.]+ \\d+\\])?", line)
        for line in errors]
    cache_miss = (code == 100 and not fatal_trust_error and bool(errors) and all(recognized_errors)
        and any(re.search(r"(?i)Unable to locate package|has no installation candidate", line) for line in errors))
    stale_archive = (code == 100 and not fatal_trust_error and bool(errors) and all(recognized_errors)
        and any(re.search(r"(?i)Failed to fetch .* 404 Not Found", line) for line in errors))
    if cache_miss or stale_archive:
        say("CNB_APT_CACHED_METADATA=package_resolution_miss" if cache_miss
            else "CNB_APT_CACHED_METADATA=archive_not_found")
        return None, True
    say("CNB_APT_RESULT=stage:cached_install exit=" + str(code))
    return code, False
def main():
    command_deadline = time.monotonic() + max(0.0, OUTER_TIMEOUT)
    apt_deadline = command_deadline - 3.0
    if apt_deadline <= time.monotonic():
        say("CNB_APT_STAGE=update COMMAND_BUDGET_EXHAUSTED")
        say("CNB_APT_RESULT=stage:update exit=124")
        best_effort_diagnostics(command_deadline)
        return 124
    installed, check_code = prerequisites_already_installed(apt_deadline)
    if installed:
        say("CNB_APT_RESULT=success")
        return 0
    if check_code is not None:
        say("CNB_APT_RESULT=stage:prerequisite_check exit=" + str(check_code))
        best_effort_diagnostics(command_deadline)
        return check_code
    cached, _ = cached_candidates_available(apt_deadline)
    if cached:
        cached_code, fallback = install_from_cached_metadata(apt_deadline)
        if not fallback:
            if cached_code == 0:
                say("CNB_APT_RESULT=success")
            else:
                best_effort_diagnostics(command_deadline)
            return cached_code
    else:
        say("CNB_APT_CACHED_METADATA=missing-or-unverified")
    update_args = [*UPDATE_OPTIONS, "update"]
    code, output = run_stage("update", update_args, apt_deadline)
    try:
        emit_output(output)
    except Exception:
        pass
    if code != 0:
        say("CNB_APT_RESULT=stage:update exit=" + str(code))
        best_effort_diagnostics(command_deadline)
        return code
    install_args = [*APT_OPTIONS, "install", "-y", *PACKAGES]
    code, output = run_stage("install", install_args, apt_deadline)
    try:
        emit_output(output)
    except Exception:
        pass
    if code != 0:
        say("CNB_APT_RESULT=stage:install exit=" + str(code))
        best_effort_diagnostics(command_deadline)
        return code
    code = verify_installed_after_install(apt_deadline)
    if code != 0:
        say("CNB_APT_RESULT=stage:post_install_verification exit=" + str(code))
        best_effort_diagnostics(command_deadline)
        return code
    say("CNB_APT_RESULT=success")
    return 0
try:
    sys.exit(main())
except KeyboardInterrupt:
    print("CNB_APT_RESULT=interrupted")
    best_effort_diagnostics(time.monotonic())
    sys.exit(130)
'''


class _CancellationRunner:
    """Stop a peer before its next remote dispatch after another role fails."""
    def __init__(self, delegate, cancellation):
        self.delegate = delegate
        self.cancellation = cancellation

    def run(self, request):
        if not self.cancellation.is_set():
            return self.delegate.run(request)
        from datetime import datetime, timezone
        from .contracts.execution import CommandResult
        now = datetime.now(timezone.utc)
        return CommandResult(action_id=request.action_id, outcome=CommandOutcome.INTERRUPTED,
            started_at=now, finished_at=now, duration_seconds=0, exit_code=None,
            stdout="", stderr="peer preparation failed; command not dispatched",
            redactions=request.redactions)

def run_bootstrap(connection: ConnectionOutput, config: BootstrapConfig, runner: CommandRunner, *, deadline: RemoteDeadline, clock: Callable[[], float] = time.monotonic) -> BootstrapResult:
    """Prepare both roles, preserving each role's evidence on peer failure."""
    sources = {source.tool: source for source in config.sources}
    roles = ((connection.vm_a, "vm_a"), (connection.vm_b, "vm_b"))

    def prepare_role(vm, role, cancellation=None):
        actions: List[RemoteActionEvidence] = []
        builds: List[BuildObservation] = []
        listeners: List[ListenerObservation] = []
        tool_index = 0
        command_runner = _CancellationRunner(runner, cancellation) if cancellation is not None else runner
        init = [(["cloud-init", "status", "--wait", "--format", "json"], "cloud_init_seconds", "cloud_init")]
        if not _identity_references_available(vm):
            failed_request, failed_result = _request_failure(f"f02r-{role}-transport-preflight", vm, connection.timeouts.command_seconds, ValueError("credential reference unavailable between VMs"))
            actions.append(_action(failed_request.action_id, "ssh", vm, failed_request, failed_result))
            return _failure_result(connection, actions, vm, failed_request, failed_result, "transport_preflight_failed", "SSH identity reference became unavailable between VM preparations", builds, listeners)
        if deadline.remaining(clock, readiness=True) <= 0:
            return BootstrapResult(succeeded=False, identity=connection.identity, deployment_id=connection.deployment_id, actions=actions, failure=AccessFailureEvidence(stage="bootstrap", role=role, category="readiness_deadline_exhausted", message="no time remains before remote preparation", occurred_at=datetime.now(timezone.utc)), builds=builds, listeners=listeners)
        for argv, timeout_name, kind in init:
            action_base = f"f02r-{role}-cloud-init"
            attempt = 0
            while True:
                remaining = deadline.remaining(clock, readiness=True)
                if remaining <= 0:
                    return BootstrapResult(succeeded=False, identity=connection.identity,
                        deployment_id=connection.deployment_id, actions=actions,
                        failure=AccessFailureEvidence(stage="bootstrap", role=role,
                            category="readiness_deadline_exhausted",
                            message="no time remains before remote preparation",
                            occurred_at=datetime.now(timezone.utc)), builds=builds, listeners=listeners)
                action_id = (action_base if attempt == 0 else f"{action_base}-retry-{attempt + 1:02d}")
                req = _request(action_id, vm, argv, min(getattr(connection.timeouts, timeout_name), remaining))
                result = _execute(command_runner, req)
                actions.append(_action(req.action_id, "ssh", vm, req, result))
                if _cloud_init_status_accepted(result.stdout, result):
                    break
                exact_gcp_key_propagation_denial = (
                    str(getattr(connection.provider, "value", connection.provider)) == "gcp"
                    and result.outcome == CommandOutcome.FAILED and result.exit_code == 255
                    and not result.stdout.strip()
                    and result.stderr.strip() == f"{vm.user}@{vm.host}: Permission denied (publickey).")
                if exact_gcp_key_propagation_denial:
                    if deadline.remaining(clock, readiness=True) > 0:
                        attempt += 1
                        continue
                    return BootstrapResult(succeeded=False, identity=connection.identity,
                        deployment_id=connection.deployment_id, actions=actions,
                        failure=AccessFailureEvidence(stage="bootstrap", vm_id=vm.host,
                            role=role, category="readiness_deadline_exhausted",
                            message="SSH key authentication did not become ready before the existing readiness deadline",
                            action_id=req.action_id, occurred_at=result.finished_at),
                        builds=builds, listeners=listeners)
                return _failure_result(connection, actions, vm, req, result, "cloud_init_failed",
                    "cloud-init completion was not observed", builds, listeners)
        if not _identity_references_available(vm):
            failed_request, failed_result = _request_failure(f"f02r-{role}-transport-preflight", vm, connection.timeouts.command_seconds, ValueError("credential reference unavailable"))
            actions.append(_action(failed_request.action_id, "ssh", vm, failed_request, failed_result))
            return _failure_result(connection, actions, vm, failed_request, failed_result, "transport_preflight_failed", "SSH identity reference became unavailable", builds, listeners)
        if role == "vm_b":
            for tool, port, stdout_path, stderr_path in (("sockperf", 11111, "server-logs/sockperf.log", "server-logs/sockperf.err"), ("iperf3", 5201, "server-logs/iperf3-server.jsonl", "server-logs/iperf3-server.err")):
                remaining = deadline.remaining(clock, readiness=True)
                if remaining <= 0:
                    return BootstrapResult(succeeded=False, identity=connection.identity, deployment_id=connection.deployment_id, actions=actions, failure=AccessFailureEvidence(stage="bootstrap", role=role, category="readiness_deadline_exhausted", message="preparation deadline exhausted before existing listener inspection", occurred_at=datetime.now(timezone.utc)), builds=builds, listeners=listeners)
                inspect_id = f"f02r-vm_b-preflight-listener-inspect-{tool}"
                inspect_request = _request(inspect_id, vm, ["systemctl", "show", f"cnb-{connection.deployment_id}-{tool}", "--property=LoadState,ActiveState,MainPID,ExecStart,StandardOutput,StandardError,Restart,Environment"], min(connection.timeouts.server_seconds, remaining))
                observed = _execute(command_runner, inspect_request)
                actions.append(_action(inspect_id, "ssh", vm, inspect_request, observed))
                if observed.outcome == CommandOutcome.SUCCEEDED:
                    load_state = dict(line.split("=", 1) for line in observed.stdout.splitlines() if "=" in line).get("LoadState")
                    if load_state != "not-found":
                        cat_remaining = deadline.remaining(clock, readiness=True)
                        if cat_remaining <= 0:
                            return BootstrapResult(succeeded=False, identity=connection.identity, deployment_id=connection.deployment_id, actions=actions, failure=AccessFailureEvidence(stage="bootstrap", role=role, category="readiness_deadline_exhausted", message="preparation deadline exhausted inspecting service log destinations", occurred_at=datetime.now(timezone.utc)), builds=builds, listeners=listeners)
                        cat_request = _request(f"f02r-vm_b-preflight-listener-config-{tool}", vm, ["systemctl", "cat", f"cnb-{connection.deployment_id}-{tool}"], min(connection.timeouts.server_seconds, cat_remaining))
                        cat_result = _execute(command_runner, cat_request); actions.append(_action(cat_request.action_id, "ssh", vm, cat_request, cat_result))
                        if (cat_result.outcome != CommandOutcome.SUCCEEDED or
                            not _unit_matches(observed.stdout, cat_result.stdout, tool, connection.private_ipv4_b, port, config.install_prefix, f"{config.workspace}/{stdout_path}", f"{config.workspace}/{stderr_path}",
                                "f02r-vm_b-listener-iperf3" if tool == "iperf3" and sources[tool].observation_patch_path else None)):
                            return BootstrapResult(succeeded=False, identity=connection.identity, deployment_id=connection.deployment_id, actions=actions, failure=AccessFailureEvidence(stage="bootstrap", role=role, category="listener_state_mismatch", message=f"existing {tool} listener conflicts before build preparation", action_id=inspect_id, occurred_at=observed.finished_at), builds=builds, listeners=listeners)
                elif observed.outcome != CommandOutcome.FAILED or not any(text in (observed.stdout + observed.stderr).lower() for text in ("not found", "no such file", "could not be found")):
                    return _failure_result(connection, actions, vm, inspect_request, observed, "listener_inspection_failed", f"could not inspect existing {tool} listener", builds, listeners)
        if config.prebuilt_bundle is not None:
            failed = _prepare_prebuilt_role(connection, vm, role, config, command_runner, deadline,
                clock, actions, builds, listeners)
            if failed is not None:
                return failed
        for source in (() if config.prebuilt_bundle is not None else config.sources):
            remaining = deadline.remaining(clock, readiness=True)
            if remaining <= 0:
                return BootstrapResult(succeeded=False, identity=connection.identity, deployment_id=connection.deployment_id, actions=actions, failure=AccessFailureEvidence(stage="bootstrap", role=role, category="readiness_deadline_exhausted", message="preparation deadline exhausted before workspace setup", occurred_at=datetime.now(timezone.utc)), builds=builds, listeners=listeners)
            identity_request = _request(f"f02r-{role}-{source.tool}-identity-preflight", vm, ["sh", "-c", _identity_preflight_script(source, config)], min(connection.timeouts.command_seconds, remaining))
            identity_result = _execute(command_runner, identity_request)
            actions.append(_action(identity_request.action_id, "ssh", vm, identity_request, identity_result))
            if identity_result.outcome != CommandOutcome.SUCCEEDED:
                return _failure_result(connection, actions, vm, identity_request, identity_result, "installed_identity_mismatch", f"existing {source.tool} source or binary identity conflicts with requested build", builds, listeners)
            remaining = deadline.remaining(clock, readiness=True)
            if remaining <= 0:
                return BootstrapResult(succeeded=False, identity=connection.identity, deployment_id=connection.deployment_id, actions=actions, failure=AccessFailureEvidence(stage="bootstrap", role=role, category="readiness_deadline_exhausted", message="preparation deadline exhausted before workspace setup", occurred_at=datetime.now(timezone.utc)), builds=builds, listeners=listeners)
            mkdir_script = f"sudo install -d -o \"$(id -un)\" -g \"$(id -gn)\" -m 0750 {shlex.quote(config.workspace)} {shlex.quote(config.install_prefix)}"
            workspace_request = _request(f"f02r-{role}-{source.tool}-workspace", vm, ["sh", "-c", mkdir_script], min(connection.timeouts.command_seconds, remaining))
            try:
                workspace_result = _execute(command_runner, workspace_request)
            except Exception as exc:
                failure = AccessFailureEvidence(stage="bootstrap", role=role, category="workspace_setup_failed", message=type(exc).__name__, action_id=workspace_request.action_id, occurred_at=datetime.now(timezone.utc))
                return BootstrapResult(succeeded=False, identity=connection.identity, deployment_id=connection.deployment_id, actions=actions, failure=failure, builds=builds, listeners=listeners)
            actions.append(_action(workspace_request.action_id, "ssh", vm, workspace_request, workspace_result))
            if workspace_result.outcome != CommandOutcome.SUCCEEDED:
                return _failure_result(connection, actions, vm, workspace_request, workspace_result, "workspace_setup_failed", "could not prepare writable deployment paths", builds, listeners)
            recipe = _recipe(source, config)
            evidence: Dict[str, str] = {}
            capability_outputs: list[str] = []
            identity_text: str | None = None
            for index, argv in enumerate(recipe):
                if not _identity_references_available(vm):
                    failed_request, failed_result = _request_failure(f"f02r-{role}-{source.tool}-transport-preflight", vm, connection.timeouts.command_seconds, ValueError("credential reference unavailable"))
                    actions.append(_action(failed_request.action_id, "ssh", vm, failed_request, failed_result))
                    return _failure_result(connection, actions, vm, failed_request, failed_result, "transport_preflight_failed", "SSH identity reference became unavailable during build", builds, listeners)
                remaining = deadline.remaining(clock, readiness=True)
                if remaining <= 0:
                    return BootstrapResult(succeeded=False, identity=connection.identity, deployment_id=connection.deployment_id, actions=actions, failure=AccessFailureEvidence(stage="bootstrap", role=role, category="readiness_deadline_exhausted", message="preparation deadline exhausted", occurred_at=datetime.now(timezone.utc)), builds=builds, listeners=listeners)
                timeout = min(connection.timeouts.command_seconds, remaining)
                aid = f"f02r-{role}-{source.tool}-{index}"
                req = _request(aid, vm, argv, timeout)
                result = _execute(command_runner, req)
                actions.append(_action(aid, "ssh", vm, req, result))
                if result.outcome != CommandOutcome.SUCCEEDED:
                    return _failure_result(connection, actions, vm, req, result, "source_build_failed", f"{source.tool} build action failed", builds, listeners)
                text = result.stdout.strip()
                for secret in (vm.authentication_reference, vm.host_key_reference):
                    text = re.sub(r"(?i)(password|token|secret|private[_ -]?key)\s*[=:]\s*\S+", r"\1=[REDACTED]", text)
                    text = text.replace(secret, "[REDACTED]")
                text = re.sub(r"-----BEGIN [^-]+-----.*?-----END [^-]+-----", "[REDACTED_KEY]", text, flags=re.DOTALL)
                if index == 2:
                    observed_hash = _sha256sum_output(text, f"{config.workspace}/{source.archive_name}")
                    if observed_hash != source.source_sha256:
                        return _failure_result(connection, actions, vm, req, result, "source_digest_mismatch", f"{source.tool} source archive digest did not match", builds, listeners)
                    evidence["source_sha256"] = observed_hash
                elif index == 5:
                    version_text = _canonical_version_text(text)
                    if not _compiler_identity_observed(version_text):
                        return _failure_result(connection, actions, vm, req, result, "compiler_identity_missing", "compiler version was not observed", builds, listeners)
                    evidence["compiler_version"] = version_text
                elif index == 6:
                    version_text = _canonical_version_text(text)
                    if source.tool == "sockperf":
                        # Pinned Sockperf 3.10 prints "sockperf, version 3.10";
                        # keep the older explicit "sockperf version" form for
                        # unpatched builds while rejecting unrelated comma text.
                        displayed = re.search(
                            r"(?im)^\s*sockperf(?:,\s+version|\s+version)\s+\d+(?:\.\d+){1,3}(?:\s|$)",
                            version_text)
                    else:
                        displayed = re.search(r"(?im)^\s*iperf3?(?:\s|:|$)", version_text)
                    if displayed is None:
                        return _failure_result(connection, actions, vm, req, result, "binary_version_missing", f"{source.tool} binary version was not observed", builds, listeners)
                    evidence["binary_version"] = version_text
                elif index == 7:
                    observed_hash = _sha256sum_output(text, f"{config.install_prefix}/bin/{source.tool}")
                    if not observed_hash:
                        return _failure_result(connection, actions, vm, req, result, "binary_hash_missing", f"{source.tool} binary hash was not observed", builds, listeners)
                    evidence["binary_sha256"] = observed_hash
                elif source.observation_patch_path is not None and index == len(recipe) - 2:
                    if text != "CNB_ACQ_V1":
                        return _failure_result(connection, actions, vm, req, result, "observation_capability_missing", f"{source.tool} installed binary lacks CNB_ACQ_V1 capability", builds, listeners)
                    evidence["observation_capability"] = text
                elif source.observation_patch_path is not None and index == len(recipe) - 1:
                    try:
                        identity = _parse_build_identity(result.stdout, source)
                    except ValueError as exc:
                        return _failure_result(connection, actions, vm, req, result, "build_identity_invalid", str(exc), builds, listeners)
                    if (identity["binary_sha256"] != evidence.get("binary_sha256")
                            or _canonical_version_text(identity["binary_version_b64_decoded"]) != evidence.get("binary_version")
                            or _canonical_version_text(identity["compiler_version_b64_decoded"]) != evidence.get("compiler_version")):
                        return _failure_result(connection, actions, vm, req, result, "build_identity_mismatch", "build identity sidecar does not match the observed compiler or installed executable", builds, listeners)
                    identity_text = result.stdout
                elif index >= 8:
                    if source.tool == "sockperf":
                        required = (["server", "-i", "-p"] if index == 9 else
                                    ["under-load", "-i", "-p", "-m", "--mps", "--reply-every", "--full-rtt", "--no-rdtsc", "--full-log", "-t"] if index == 10 else [])
                    else:
                        required = _required_capabilities(source.tool)
                    if not _capabilities_observed(text, source.tool, required=required):
                        return _failure_result(connection, actions, vm, req, result, "capability_missing", f"{source.tool} required capability help was incomplete", builds, listeners)
                    capability_outputs.append(text)
            evidence["capabilities"] = "\n".join(capability_outputs)
            binary_path = f"{config.install_prefix}/bin/{source.tool}"
            builds.append(BuildObservation(role=role, tool=source.tool, source_reference=source.source_reference,
                                           source_sha256=evidence["source_sha256"], compiler_version=evidence["compiler_version"],
                                           binary_path=binary_path, binary_version=evidence["binary_version"], binary_sha256=evidence["binary_sha256"],
                                           capabilities=_required_capabilities(source.tool),
                                           artifact_id=f"f02r-{role}-{source.tool}-build",
                                           upstream_commit=source.upstream_commit,
                                           patch_path=source.observation_patch_path,
                                           patch_sha256=source.observation_patch_sha256,
                                           build_configuration=(f"CC=${{CC:-cc}}; compiler={evidence['compiler_version']}; ./configure --prefix={config.install_prefix}; make -j2") if source.observation_patch_path else None,
                                           observation_capability=evidence.get("observation_capability"),
                                           observation_semantics=("sockperf-3.10-enabled-v1" if source.tool == "sockperf" else "iperf-3.17.1-stats-v1") if evidence.get("observation_capability") else None,
                                           identity_bytes=identity_text))
        if role == "vm_b":
            # Establish the private-only ingress chain before starting either listener.
            chain = f"cnb_{re.sub(r'[^A-Za-z0-9_]', '_', connection.deployment_id)[:32]}"
            pre_id = "f02r-vm_b-acl-preflight-inspect"
            pre_remaining = deadline.remaining(clock, readiness=True)
            if pre_remaining <= 0:
                return BootstrapResult(succeeded=False, identity=connection.identity, deployment_id=connection.deployment_id, actions=actions, failure=AccessFailureEvidence(stage="bootstrap", role=role, category="readiness_deadline_exhausted", message="preparation deadline exhausted before guest restriction", occurred_at=datetime.now(timezone.utc)), builds=builds, listeners=listeners)
            pre_request = _request(pre_id, vm, ["sudo", "nft", "-n", "-y", "list", "chain", "inet", "cnb_f02r", chain], min(connection.timeouts.command_seconds, pre_remaining))
            pre_result = _execute(command_runner, pre_request)
            actions.append(_action(pre_id, "ssh", vm, pre_request, pre_result))
            if pre_result.outcome == CommandOutcome.SUCCEEDED:
                if not _acl_matches(pre_result.stdout, connection.private_ipv4_a, connection.private_ipv4_b, chain):
                    return _failure_result(connection, actions, vm, pre_request, pre_result, "listener_acl_mismatch", "existing guest benchmark ACL does not match this deployment", builds, listeners)
            elif pre_result.outcome == CommandOutcome.FAILED and any(text in (pre_result.stdout + pre_result.stderr).lower() for text in ("no such file", "does not exist", "not found")):
                rules = [
                    ["sudo", "sh", "-c", "nft list table inet cnb_f02r >/dev/null 2>&1 || nft add table inet cnb_f02r"],
                    ["sudo", "nft", "add", "chain", "inet", "cnb_f02r", chain, "{", "type", "filter", "hook", "input", "priority", "-10", ";", "policy", "accept", ";", "}"],
                    ["sudo", "nft", "add", "rule", "inet", "cnb_f02r", chain, "ip", "saddr", f"{connection.private_ipv4_a}/32", "ip", "daddr", connection.private_ipv4_b, "udp", "dport", "11111", "accept"],
                    ["sudo", "nft", "add", "rule", "inet", "cnb_f02r", chain, "ip", "daddr", connection.private_ipv4_b, "udp", "dport", "11111", "drop"],
                    ["sudo", "nft", "add", "rule", "inet", "cnb_f02r", chain, "ip", "saddr", f"{connection.private_ipv4_a}/32", "ip", "daddr", connection.private_ipv4_b, "tcp", "dport", "5201", "accept"],
                    ["sudo", "nft", "add", "rule", "inet", "cnb_f02r", chain, "ip", "daddr", connection.private_ipv4_b, "tcp", "dport", "5201", "drop"],
                ]
                for index, argv in enumerate(rules):
                    remaining = deadline.remaining(clock, readiness=True)
                    if remaining <= 0:
                        return BootstrapResult(succeeded=False, identity=connection.identity, deployment_id=connection.deployment_id, actions=actions, failure=AccessFailureEvidence(stage="bootstrap", role=role, category="readiness_deadline_exhausted", message="preparation deadline exhausted while restricting guest ingress", occurred_at=datetime.now(timezone.utc)), builds=builds, listeners=listeners)
                    request = _request(f"f02r-vm_b-acl-pre-create-{index}", vm, argv, min(connection.timeouts.command_seconds, remaining))
                    result = _execute(command_runner, request)
                    actions.append(_action(request.action_id, "ssh", vm, request, result))
                    if result.outcome != CommandOutcome.SUCCEEDED:
                        return _failure_result(connection, actions, vm, request, result, "listener_acl_failed", "guest benchmark ingress restriction failed", builds, listeners)
            else:
                return _failure_result(connection, actions, vm, pre_request, pre_result, "listener_acl_inspection_failed", "could not inspect guest benchmark ACL", builds, listeners)
            for tool, protocol, port, stdout_path, stderr_path in (("sockperf", "udp", 11111, "server-logs/sockperf.log", "server-logs/sockperf.err"), ("iperf3", "tcp", 5201, "server-logs/iperf3-server.jsonl", "server-logs/iperf3-server.err")):
                prefix = config.install_prefix
                address = connection.private_ipv4_b
                server_argv = [f"{prefix}/bin/{tool}", *( ["server", "-i", address, "-p", str(port)] if tool == "sockperf" else ["-s", "-B", address, "-p", str(port), "--json-stream", "--forceflush"])]
                unit = f"cnb-{connection.deployment_id}-{tool}"
                inspect_id = f"f02r-vm_b-listener-inspect-{tool}"
                remaining = deadline.remaining(clock, readiness=True)
                if remaining <= 0:
                    return BootstrapResult(succeeded=False, identity=connection.identity, deployment_id=connection.deployment_id, actions=actions, failure=AccessFailureEvidence(stage="bootstrap", role=role, category="readiness_deadline_exhausted", message="preparation deadline exhausted before listener inspection", occurred_at=datetime.now(timezone.utc)), builds=builds, listeners=listeners)
                inspect_request = _request(inspect_id, vm, ["systemctl", "show", unit, "--property=LoadState,ActiveState,MainPID,ExecStart,StandardOutput,StandardError,Restart,Environment"], min(connection.timeouts.server_seconds, remaining))
                inspect_result = _execute(command_runner, inspect_request)
                actions.append(_action(inspect_id, "ssh", vm, inspect_request, inspect_result))
                if inspect_result.outcome == CommandOutcome.SUCCEEDED:
                    output = inspect_result.stdout
                    fields = dict(line.split("=", 1) for line in output.splitlines() if "=" in line)
                    if fields.get("LoadState") == "not-found":
                        pass
                    else:
                        cat_remaining = deadline.remaining(clock, readiness=True)
                        if cat_remaining <= 0:
                            return BootstrapResult(succeeded=False, identity=connection.identity, deployment_id=connection.deployment_id, actions=actions, failure=AccessFailureEvidence(stage="bootstrap", vm_id=vm.host, role=role, category="readiness_deadline_exhausted", message="deadline exhausted before service log destination observation", occurred_at=datetime.now(timezone.utc)), builds=builds, listeners=listeners)
                        cat_request = _request(f"f02r-vm_b-listener-config-{tool}", vm, ["systemctl", "cat", unit], min(connection.timeouts.server_seconds, cat_remaining))
                        cat_result = _execute(command_runner, cat_request); actions.append(_action(cat_request.action_id, "ssh", vm, cat_request, cat_result))
                        if cat_result.outcome != CommandOutcome.SUCCEEDED or not _unit_matches(output, cat_result.stdout, tool, address, port, prefix, f"{config.workspace}/{stdout_path}", f"{config.workspace}/{stderr_path}",
                                "f02r-vm_b-listener-iperf3" if tool == "iperf3" and sources[tool].observation_patch_path else None):
                            return BootstrapResult(succeeded=False, identity=connection.identity, deployment_id=connection.deployment_id, actions=actions, failure=AccessFailureEvidence(stage="bootstrap", role=role, category="listener_state_mismatch", message=f"existing {tool} unit does not match requested output mode/path", occurred_at=cat_result.finished_at), builds=builds, listeners=listeners)
                        proc_id = f"f02r-vm_b-listener-process-{tool}"
                        proc_remaining = deadline.remaining(clock, readiness=True)
                        if proc_remaining <= 0:
                            return BootstrapResult(succeeded=False, identity=connection.identity, deployment_id=connection.deployment_id, actions=actions, failure=AccessFailureEvidence(stage="bootstrap", vm_id=vm.host, role=role, category="readiness_deadline_exhausted", message="listener verification consumed the preparation deadline", occurred_at=datetime.now(timezone.utc)), builds=builds, listeners=listeners)
                        proc_request = _request(proc_id, vm, _process_identity_command(f"cnb-{connection.deployment_id}-{tool}", f"{prefix}/bin/{tool}"), min(connection.timeouts.server_seconds, proc_remaining))
                        proc_result = _execute(command_runner, proc_request)
                        actions.append(_action(proc_id, "ssh", vm, proc_request, proc_result))
                        build = next(b for b in builds if b.role == "vm_b" and b.tool == tool)
                        if proc_result.outcome != CommandOutcome.SUCCEEDED or not _process_identity_matches(proc_result.stdout, build.binary_path, build.binary_sha256):
                            return _failure_result(connection, actions, vm, proc_request, proc_result, "listener_process_mismatch", f"live {tool} executable did not match its recorded binary", builds, listeners)
                        process_identity = _process_identity_receipt(proc_result.stdout, build.binary_path, build.binary_sha256)
                        listeners.append(ListenerObservation(tool=tool, address=address, protocol=protocol, port=port,
                            unit=unit, binary_path=f"{prefix}/bin/{tool}", stdout_path=f"{config.workspace}/{stdout_path}",
                            stderr_path=f"{config.workspace}/{stderr_path}", allowed_source=f"{connection.private_ipv4_a}/32", state="active",
                            **(process_identity or {})))
                        continue
                elif inspect_result.outcome != CommandOutcome.FAILED or not any(text in (inspect_result.stdout + inspect_result.stderr).lower() for text in ("not found", "no such file", "could not be found")):
                    return _failure_result(connection, actions, vm, inspect_request, inspect_result, "listener_inspection_failed", f"could not inspect existing {tool} listener", builds, listeners)
                stdout_abs = f"{config.workspace}/{stdout_path}"
                stderr_abs = f"{config.workspace}/{stderr_path}"
                mkdir_id = f"f02r-vm_b-listener-log-directory-{tool}"
                mkdir_remaining = deadline.remaining(clock, readiness=True)
                if mkdir_remaining <= 0:
                    return BootstrapResult(succeeded=False, identity=connection.identity, deployment_id=connection.deployment_id, actions=actions, failure=AccessFailureEvidence(stage="bootstrap", role=role, category="readiness_deadline_exhausted", message="preparation deadline exhausted before log setup", occurred_at=datetime.now(timezone.utc)), builds=builds, listeners=listeners)
                mkdir_request = _request(mkdir_id, vm, ["sudo", "install", "-d", "-m", "0755", str(PurePosixPath(stdout_abs).parent)], min(connection.timeouts.command_seconds, mkdir_remaining))
                mkdir_result = _execute(command_runner, mkdir_request)
                actions.append(_action(mkdir_id, "ssh", vm, mkdir_request, mkdir_result))
                if mkdir_result.outcome != CommandOutcome.SUCCEEDED:
                    return _failure_result(connection, actions, vm, mkdir_request, mkdir_result, "listener_log_setup_failed", f"could not prepare {tool} log destination", builds, listeners)
                command = ["sudo", "systemd-run", "--unit", unit, "--property=Restart=no", "--property=UMask=0022", "--property=StandardOutput=append:" + stdout_abs, "--property=StandardError=append:" + stderr_abs]
                if tool == "iperf3" and sources[tool].observation_patch_path:
                    command.append("--property=Environment=CNB_ACQUISITION_ID=f02r-vm_b-listener-iperf3")
                command.extend(server_argv)
                aid = f"f02r-vm_b-listener-{tool}"
                remaining = deadline.remaining(clock, readiness=True)
                if remaining <= 0:
                    return BootstrapResult(succeeded=False, identity=connection.identity, deployment_id=connection.deployment_id, actions=actions, failure=AccessFailureEvidence(stage="bootstrap", role=role, category="readiness_deadline_exhausted", message="preparation deadline exhausted before listeners", occurred_at=datetime.now(timezone.utc)), builds=builds, listeners=listeners)
                req = _request(aid, vm, command, min(connection.timeouts.server_seconds, remaining))
                result = _execute(command_runner, req)
                actions.append(_action(aid, "ssh", vm, req, result))
                if result.outcome != CommandOutcome.SUCCEEDED:
                    return _failure_result(connection, actions, vm, req, result, "listener_setup_failed", f"{tool} listener was not observed", builds, listeners)
                verify_id = f"f02r-vm_b-listener-verify-{tool}"
                verify_remaining = deadline.remaining(clock, readiness=True)
                if verify_remaining <= 0:
                    return BootstrapResult(succeeded=False, identity=connection.identity, deployment_id=connection.deployment_id, actions=actions, failure=AccessFailureEvidence(stage="bootstrap", role=role, category="readiness_deadline_exhausted", message="preparation deadline exhausted before listener identity verification", occurred_at=datetime.now(timezone.utc)), builds=builds, listeners=listeners)
                verify_request = _request(verify_id, vm, ["systemctl", "show", unit, "--property=LoadState,ActiveState,MainPID,ExecStart,StandardOutput,StandardError,Restart,Environment"], min(connection.timeouts.server_seconds, verify_remaining))
                verify_result = _execute(command_runner, verify_request)
                actions.append(_action(verify_id, "ssh", vm, verify_request, verify_result))
                cat_remaining = deadline.remaining(clock, readiness=True)
                if cat_remaining <= 0:
                    return BootstrapResult(succeeded=False, identity=connection.identity, deployment_id=connection.deployment_id, actions=actions, failure=AccessFailureEvidence(stage="bootstrap", vm_id=vm.host, role=role, category="readiness_deadline_exhausted", message="deadline exhausted before service output path verification", occurred_at=datetime.now(timezone.utc)), builds=builds, listeners=listeners)
                cat_request = _request(f"f02r-vm_b-listener-config-{tool}", vm, ["systemctl", "cat", unit], min(connection.timeouts.server_seconds, cat_remaining))
                cat_result = _execute(command_runner, cat_request); actions.append(_action(cat_request.action_id, "ssh", vm, cat_request, cat_result))
                observation_id = "f02r-vm_b-listener-iperf3" if tool == "iperf3" and sources[tool].observation_patch_path else None
                unit_diagnostic = _unit_match_diagnostic(verify_result.stdout, cat_result.stdout, tool, address, port,
                    prefix, stdout_abs, stderr_abs, observation_id)
                if (verify_result.outcome != CommandOutcome.SUCCEEDED or cat_result.outcome != CommandOutcome.SUCCEEDED
                        or not unit_diagnostic["matches"]):
                    failed = _failure_result(connection, actions, vm, verify_request, verify_result,
                        "listener_identity_unverified", f"{tool} process or listener identity was not observed", builds, listeners)
                    details = dict(failed.failure.details)
                    if verify_result.outcome != CommandOutcome.SUCCEEDED:
                        first_failed = "systemctl_show.command_succeeded"
                    elif cat_result.outcome != CommandOutcome.SUCCEEDED:
                        first_failed = "systemctl_cat.command_succeeded"
                    else:
                        first_failed = unit_diagnostic["first_failed_predicate"]
                    cat_stdout = _redact_systemd_environment(cat_result.stdout)
                    for secret in (vm.authentication_reference, vm.host_key_reference):
                        if secret:
                            cat_stdout = _scrub(cat_stdout, secret)
                    details["listener_identity"] = {
                        "first_failed_predicate": first_failed,
                        "systemctl_show_outcome": str(verify_result.outcome),
                        "systemctl_show_exit_code": verify_result.exit_code,
                        "systemctl_cat_outcome": str(cat_result.outcome),
                        "systemctl_cat_exit_code": cat_result.exit_code,
                        "systemctl_cat_source_bytes": len(cat_result.stdout.encode("utf-8")),
                        "systemctl_cat_stdout": cat_stdout,
                    }
                    return failed.model_copy(update={"failure": failed.failure.model_copy(update={"details": details})})
                proc_id = f"f02r-vm_b-listener-process-{tool}"
                proc_remaining = deadline.remaining(clock, readiness=True)
                if proc_remaining <= 0:
                    return BootstrapResult(succeeded=False, identity=connection.identity, deployment_id=connection.deployment_id, actions=actions, failure=AccessFailureEvidence(stage="bootstrap", vm_id=vm.host, role=role, category="readiness_deadline_exhausted", message="listener verification consumed the preparation deadline", occurred_at=datetime.now(timezone.utc)), builds=builds, listeners=listeners)
                proc_request = _request(proc_id, vm, _process_identity_command(unit, f"{prefix}/bin/{tool}"), min(connection.timeouts.server_seconds, proc_remaining))
                proc_result = _execute(command_runner, proc_request)
                actions.append(_action(proc_id, "ssh", vm, proc_request, proc_result))
                build = next(b for b in builds if b.role == "vm_b" and b.tool == tool)
                if proc_result.outcome != CommandOutcome.SUCCEEDED or not _process_identity_matches(proc_result.stdout, build.binary_path, build.binary_sha256):
                    return _failure_result(connection, actions, vm, proc_request, proc_result, "listener_process_mismatch", f"live {tool} executable did not match its recorded binary", builds, listeners)
                process_identity = _process_identity_receipt(proc_result.stdout, build.binary_path, build.binary_sha256)
                listeners.append(ListenerObservation(tool=tool, address=address, protocol=protocol, port=port,
                    unit=unit, binary_path=f"{prefix}/bin/{tool}", stdout_path=stdout_abs,
                    stderr_path=stderr_abs, allowed_source=f"{connection.private_ipv4_a}/32", state="active",
                    **(process_identity or {})))
            chain = f"cnb_{re.sub(r'[^A-Za-z0-9_]', '_', connection.deployment_id)[:32]}"
            inspect_id = "f02r-vm_b-acl-inspect"
            remaining = deadline.remaining(clock, readiness=True)
            if remaining <= 0:
                return BootstrapResult(succeeded=False, identity=connection.identity, deployment_id=connection.deployment_id, actions=actions, failure=AccessFailureEvidence(stage="bootstrap", role=role, category="readiness_deadline_exhausted", message="preparation deadline exhausted before ACL inspection", occurred_at=datetime.now(timezone.utc)), builds=builds, listeners=listeners)
            inspect = _request(inspect_id, vm, ["sudo", "nft", "-n", "-y", "list", "chain", "inet", "cnb_f02r", chain], min(connection.timeouts.command_seconds, remaining))
            acl_result = _execute(command_runner, inspect)
            actions.append(_action(inspect_id, "ssh", vm, inspect, acl_result))
            expected_acl = [f"{connection.private_ipv4_a}/32", connection.private_ipv4_b, "11111", "5201", "drop", "hook input"]
            if acl_result.outcome == CommandOutcome.SUCCEEDED:
                if not _acl_matches(acl_result.stdout, connection.private_ipv4_a, connection.private_ipv4_b, chain):
                    return _failure_result(connection, actions, vm, inspect, acl_result, "listener_acl_mismatch", "existing guest benchmark ACL does not match this deployment", builds, listeners)
            elif acl_result.outcome == CommandOutcome.FAILED and any(text in (acl_result.stdout + acl_result.stderr).lower() for text in ("no such file", "does not exist", "not found")):
                rules = [
                    ["sudo", "sh", "-c", "nft list table inet cnb_f02r >/dev/null 2>&1 || nft add table inet cnb_f02r"],
                    ["sudo", "nft", "add", "chain", "inet", "cnb_f02r", chain, "{", "type", "filter", "hook", "input", "priority", "-10", ";", "policy", "accept", ";", "}"],
                    ["sudo", "nft", "add", "rule", "inet", "cnb_f02r", chain, "ip", "saddr", f"{connection.private_ipv4_a}/32", "ip", "daddr", connection.private_ipv4_b, "udp", "dport", "11111", "accept"],
                    ["sudo", "nft", "add", "rule", "inet", "cnb_f02r", chain, "ip", "daddr", connection.private_ipv4_b, "udp", "dport", "11111", "drop"],
                    ["sudo", "nft", "add", "rule", "inet", "cnb_f02r", chain, "ip", "saddr", f"{connection.private_ipv4_a}/32", "ip", "daddr", connection.private_ipv4_b, "tcp", "dport", "5201", "accept"],
                    ["sudo", "nft", "add", "rule", "inet", "cnb_f02r", chain, "ip", "daddr", connection.private_ipv4_b, "tcp", "dport", "5201", "drop"],
                ]
                for index, argv in enumerate(rules):
                    aid = f"f02r-vm_b-acl-create-{index}"
                    remaining = deadline.remaining(clock, readiness=True)
                    if remaining <= 0:
                        return BootstrapResult(succeeded=False, identity=connection.identity, deployment_id=connection.deployment_id, actions=actions, failure=AccessFailureEvidence(stage="bootstrap", role=role, category="readiness_deadline_exhausted", message="preparation deadline exhausted while applying ACL", occurred_at=datetime.now(timezone.utc)), builds=builds, listeners=listeners)
                    request = _request(aid, vm, argv, min(connection.timeouts.command_seconds, remaining))
                    result = _execute(command_runner, request)
                    actions.append(_action(aid, "ssh", vm, request, result))
                    if result.outcome != CommandOutcome.SUCCEEDED:
                        return _failure_result(connection, actions, vm, request, result, "listener_acl_failed", "guest benchmark ingress restriction failed", builds, listeners)
            else:
                return _failure_result(connection, actions, vm, inspect, acl_result, "listener_acl_inspection_failed", "could not inspect guest benchmark ACL", builds, listeners)
        if deadline.remaining(clock, readiness=True) <= 0:
            return BootstrapResult(succeeded=False, identity=connection.identity, deployment_id=connection.deployment_id, actions=actions,
                                   failure=AccessFailureEvidence(stage="bootstrap", category="readiness_deadline_exhausted", message="preparation completed after the original deadline", occurred_at=datetime.now(timezone.utc)), builds=builds, listeners=listeners)
        # A role contributes only half of the campaign-wide build set, so it
        # cannot satisfy BootstrapResult's complete-success invariant alone.
        return BootstrapResult(succeeded=False, identity=connection.identity, deployment_id=connection.deployment_id,
            actions=actions, builds=builds, listeners=listeners)

    outcomes = {}
    primary_failure = None
    if getattr(runner, "supports_concurrent_commands", False):
        from concurrent.futures import ThreadPoolExecutor, as_completed
        from threading import Event
        cancellation = Event()
        with ThreadPoolExecutor(max_workers=2, thread_name_prefix="cnb-bootstrap") as pool:
            futures = {pool.submit(prepare_role, vm, role, cancellation): role for vm, role in roles}
            for future in as_completed(futures):
                role = futures[future]
                try:
                    outcome = future.result()
                except BaseException as exc:
                    outcome = BootstrapResult(succeeded=False, identity=connection.identity,
                        deployment_id=connection.deployment_id,
                        failure=AccessFailureEvidence(stage="bootstrap", role=role,
                            category="preparation_worker_failed", message=type(exc).__name__,
                            occurred_at=datetime.now(timezone.utc)))
                outcomes[role] = outcome
                if outcome.failure is not None:
                    if primary_failure is None:
                        primary_failure = outcome
                    cancellation.set()
    else:
        for vm, role in roles:
            outcome = prepare_role(vm, role)
            outcomes[role] = outcome
            if outcome.failure is not None:
                primary_failure = outcome
                break

    actions = [action for _, role in roles for action in outcomes.get(role, BootstrapResult(
        succeeded=False, identity=connection.identity, deployment_id=connection.deployment_id)).actions]
    builds = [build for _, role in roles for build in outcomes.get(role, BootstrapResult(
        succeeded=False, identity=connection.identity, deployment_id=connection.deployment_id)).builds]
    listeners = [listener for _, role in roles for listener in outcomes.get(role, BootstrapResult(
        succeeded=False, identity=connection.identity, deployment_id=connection.deployment_id)).listeners]
    failures = [outcomes[role] for _, role in roles if role in outcomes and outcomes[role].failure is not None]
    if failures:
        failed = primary_failure or failures[0]
        return BootstrapResult(succeeded=False, identity=connection.identity, deployment_id=connection.deployment_id,
            actions=actions, failure=failed.failure, builds=builds, listeners=listeners)
    if len(outcomes) != 2:
        return BootstrapResult(succeeded=False, identity=connection.identity, deployment_id=connection.deployment_id,
            actions=actions, failure=AccessFailureEvidence(stage="bootstrap", role="vm_b",
                category="readiness_deadline_exhausted", message="preparation stopped after peer failure",
                occurred_at=datetime.now(timezone.utc)), builds=builds, listeners=listeners)
    return BootstrapResult(succeeded=True, identity=connection.identity, deployment_id=connection.deployment_id,
        actions=actions, builds=builds, listeners=listeners)
