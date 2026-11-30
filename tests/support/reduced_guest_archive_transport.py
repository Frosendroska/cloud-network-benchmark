"""Full-native offline transport for F09 guest archive creation and parts.

This response leaf inherits only the existing source command responder. The
production F09 retrieval callback, inventory, archive writer, staging rules,
EOF proof validation and closed archive validators remain in the call path.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import base64
from datetime import datetime, timedelta
from pathlib import Path, PurePosixPath

from cloud_network_benchmark.contracts.execution import BOUNDED_COPY_EOF_MARKER, CommandResult

# Importing this class supplies source-shaped provider/guest command bodies
# only; its module-level pytest marks are not copied to this module or class.
from tests.integration.test_f09_aws_runtime_factory import FakePreparedAwsRunner


class ReducedGuestArchiveTransport(FakePreparedAwsRunner):
    """Extend the real full-native fixture with actual local guest archive work.

    ``workspace_roots`` and ``native_root`` are populated by the reduced
    command router after construction. The archive/helper trees are derived
    lazily beside those actual per-deployment roots, keeping the six provider
    and parent contexts isolated.
    """

    def __init__(self):
        super().__init__()
        self.archive_receive_ids: list[str] = []
        self.azure_recoverable_cloud_init = None
        self._archive_roots: dict[str, Path] | None = None
        self._archive_helpers: dict[str, Path] | None = None
        self._selected_bundle_key: tuple[str, str] | None = None
        self._selected_bundle_data: dict | None = None
        self.guest_finished_at = None

    def _producer_closure_time(self, *, second_precision: bool = False):
        observed = self._now()
        if self.guest_finished_at is not None:
            observed = max(observed, self.guest_finished_at)
        if second_precision and observed.microsecond:
            observed = observed.replace(microsecond=0) + timedelta(seconds=1)
        return observed

    def _selected_bundle_manifest(self):
        config = getattr(self, "cal_bootstrap_config", None)
        bundle = getattr(config, "prebuilt_bundle", None) if config is not None else None
        if bundle is None:
            raise ValueError("fake guest tool identity has no frozen selected bundle")
        key = (bundle.path, bundle.sha256)
        if self._selected_bundle_key != key:
            from cloud_network_benchmark.build_bundle import inspect_bundle
            self._selected_bundle_data = inspect_bundle(Path(bundle.path), bundle.sha256,
                config.sources)
            self._selected_bundle_key = key
        return config, bundle, self._selected_bundle_data

    def _archive_paths(self) -> tuple[dict[str, Path], dict[str, Path]]:
        if self._archive_roots is None or self._archive_helpers is None:
            if not self.workspace_roots or not self.deployment_id:
                raise ValueError("actual workspace roots and deployment identity must be bound before archive use")
            base = Path(self.workspace_roots["vm_a"]).resolve(strict=False).parent / "guest-archive-transport"
            self._archive_roots = {role: base / "archives" / role for role in ("vm_a", "vm_b")}
            self._archive_helpers = {role: base / "helpers" / role for role in ("vm_a", "vm_b")}
        return self._archive_roots, self._archive_helpers

    def _role_for_action(self, action_id: str) -> str:
        matches = [role for role in ("vm_a", "vm_b") if action_id.endswith("-" + role)
            or ("-" + role + "-") in action_id]
        if len(matches) != 1:
            raise ValueError(f"archive action does not identify exactly one guest role: {action_id}")
        return matches[0]

    def _mapped_guest_path(self, role: str, remote_path: str) -> Path:
        archives, helpers = self._archive_paths()
        if (not remote_path.startswith("/") or PurePosixPath(remote_path).as_posix() != remote_path
                or ".." in PurePosixPath(remote_path).parts):
            raise ValueError("guest archive path must be normalized and absolute")
        helper_prefix = f"/tmp/cnb-guest-archive-{self.deployment_id}-{role}"
        archive_prefix = f"/tmp/cnb-closed-{self.deployment_id}-{role}"
        remote = PurePosixPath(remote_path)
        for prefix, root in ((helper_prefix, helpers[role]), (archive_prefix, archives[role])):
            base = PurePosixPath(prefix)
            if remote == base or base in remote.parents:
                relative = remote.relative_to(base)
                target = root.joinpath(*relative.parts)
                if not target.resolve(strict=False).is_relative_to(root.resolve(strict=False)):
                    raise ValueError("mapped guest archive path escaped its role root")
                return target
        raise ValueError(f"unexpected archive guest path: {remote_path}")

    def _command_result(self, request, *, stdout: str = "") -> CommandResult:
        return CommandResult(action_id=request.action_id, outcome="succeeded",
            started_at=self._now(), finished_at=self._now(), duration_seconds=0,
            exit_code=0, stdout=stdout, stderr="")

    def _prebuilt_install_response(self, request, role: str) -> str:
        """Build the fake guest receipt from the selected bundle and real installer argv."""
        config, bundle, manifest = self._selected_bundle_manifest()
        from cloud_network_benchmark.bootstrap import _required_capabilities
        from cloud_network_benchmark.build_bundle import linux_installer_script
        caps = {source.tool: _required_capabilities(source.tool) for source in config.sources}
        pins = {source.tool: {"source_reference": source.source_reference,
            "source_sha256": source.source_sha256, "upstream_commit": source.upstream_commit,
            "patch_path": source.observation_patch_path,
            "patch_sha256": source.observation_patch_sha256} for source in config.sources}
        remote_bundle = f"{config.workspace}/prebuilt-{bundle.sha256}.tar.gz"
        script = linux_installer_script(remote_bundle, bundle.sha256,
            config.install_prefix, role, caps, pins)
        expected = ["python3", "-c", f"exec(bytes.fromhex('{script.encode().hex()}'))"]
        if shlex.split(request.argv[-1]) != expected:
            raise ValueError("prebuilt install request differs from the frozen bundle and source pins")

        rows = {}
        for tool in ("sockperf", "iperf3"):
            receipt = manifest["tools"][tool]
            version = str(receipt["binary_version"]).strip()
            compiler = receipt["c_compiler_version"]
            build_configuration = (f"CC=${{CC:-cc}}; compiler={compiler}; "
                + " ".join(receipt["configure_flags"]) + "; make -j2")
            b64 = lambda value: base64.b64encode(value.encode()).decode()
            identity = "\n".join(("CNB_BUILD_V1", f"tool={tool}",
                f"source_reference={receipt['source_reference']}",
                f"source_sha256={receipt['source_sha256']}",
                f"upstream_commit={receipt['upstream_commit']}",
                f"patch_path={receipt['patch_path']}",
                f"patch_sha256={receipt['patch_sha256']}",
                f"compiler_version_b64={b64(compiler)}",
                f"build_configuration_b64={b64(build_configuration)}",
                f"binary_path={config.install_prefix}/bin/{tool}",
                f"binary_version_b64={b64(version)}",
                f"binary_sha256={receipt['binary_sha256']}",
                "observation_capability=CNB_ACQ_V1",
                "observation_semantics=" + ("sockperf-3.10-enabled-v1" if tool == "sockperf"
                    else "iperf-3.17.1-stats-v1"),
                "capabilities=" + ",".join(receipt["capabilities"]), ""))
            origin = {"schema": "CNB_PREBUILT_V1", "origin": "controller-prebuilt",
                "tool": tool, "role": role, "binary_sha256": receipt["binary_sha256"],
                "build_host": {key: receipt[key] for key in ("c_compiler_version",
                    "cxx_compiler_version", "c_target_triple", "cxx_target_triple")},
                "bundle_sha256": bundle.sha256,
                "bundle_artifact_id": "f02r-controller-prebuilt-bundle",
                "controller_receipt": receipt,
                "guest_verification": {"binary_sha256": receipt["binary_sha256"],
                    "binary_version": version,
                    "binary_path": f"{config.install_prefix}/bin/{tool}",
                    "elf_header": "ELF Header: Class: ELF64; Machine: Advanced Micro Devices X86-64",
                    "guest_glibc": "ldd (Ubuntu GLIBC 2.39-0ubuntu8)",
                    "guest_dependencies": "libc.so.6 => /lib/x86_64-linux-gnu/libc.so.6"}}
            modes = ({"server": "Usage: sockperf server -i -p",
                "under-load": "Usage: sockperf under-load -i -p --full-rtt --no-rdtsc --full-log"}
                if tool == "sockperf" else {})
            rows[tool] = {"binary_version": version,
                "binary_sha256": receipt["binary_sha256"],
                "binary_path": f"{config.install_prefix}/bin/{tool}",
                "identity_bytes": identity,
                "origin_proof_bytes": json.dumps(origin, sort_keys=True) + "\n",
                "help_outputs": {"main": "Usage: tool " + " ".join(caps[tool]),
                    "modes": modes}}
        return json.dumps(rows, sort_keys=True)

    def _selected_process_identity(self, request, tool: str) -> str:
        from cloud_network_benchmark.bootstrap import _process_identity_command
        config, _bundle, manifest = self._selected_bundle_manifest()
        unit = f"cnb-{self.deployment_id}-{tool}"
        binary = f"{config.install_prefix}/bin/{tool}"
        expected = _process_identity_command(unit, binary)
        if shlex.split(request.argv[-1]) != expected:
            raise ValueError("guest process identity request differs from the selected installed tool")
        receipt = manifest["tools"][tool]
        pid = 20 if tool == "sockperf" else 21
        boot_id = "12345678-1234-4234-8234-123456789abc"
        return (f"{binary}\n{receipt['binary_sha256']} /proc/{pid}/exe\n"
            + json.dumps({"pid": pid, "boot_id": boot_id,
                "start_ticks": 100 + pid}, sort_keys=True))

    def _copy_to_guest(self, request, role: str) -> CommandResult:
        source = Path(request.argv[-2])
        target = request.argv[-1]
        vm = (self.connection.vm_a if role == "vm_a" else self.connection.vm_b)
        expected_target = f"{vm.user}@{vm.host}:"
        if not target.startswith(expected_target):
            raise ValueError("archive helper transfer target differs from the bound guest endpoint")
        destination = self._mapped_guest_path(role, target.split(":", 1)[1])
        if source.is_symlink() or not source.is_file():
            raise ValueError("archive helper source must be an actual regular file")
        destination.parent.mkdir(parents=True, exist_ok=True)
        if destination.exists() or destination.is_symlink():
            raise FileExistsError("archive helper destination already exists")
        shutil.copyfile(source, destination)
        return self._command_result(request)

    def _create_guest_archive(self, request, role: str) -> CommandResult:
        if not request.argv or Path(request.argv[0]).name != "ssh" or request.action_type != "ssh":
            raise ValueError("guest archive execution requires the actual SSH command shape")
        if (len(request.argv) < 2 or (request.argv[-2] != f"{self.connection.vm_a.user}@{self.connection.vm_a.host}"
                and request.argv[-2] != f"{self.connection.vm_b.user}@{self.connection.vm_b.host}")):
            raise ValueError("guest archive execution target is not one of the bound VM endpoints")
        vm = self.connection.vm_a if role == "vm_a" else self.connection.vm_b
        if request.argv[-2] != f"{vm.user}@{vm.host}":
            raise ValueError("guest archive action role differs from its actual VM endpoint")
        outer = shlex.split(request.argv[-1])
        if len(outer) != 3 or outer[:2] != ["sh", "-c"]:
            raise ValueError("guest archive command must use the production sh -c transport")
        args = shlex.split(outer[2])
        if (len(args) < 5 or args[0] != "env" or not args[1].startswith("PYTHONPATH=")
                or Path(args[2]).name != "python3" or args[3:5] != ["-m", "cloud_network_benchmark.guest_archive"]):
            raise ValueError("guest archive request differs from the bounded source helper invocation")

        def option(name: str) -> str:
            try:
                return args[args.index(name) + 1]
            except (ValueError, IndexError) as exc:
                raise ValueError(f"guest archive request is missing {name}") from exc

        source_path = option("--source")
        archive_path = option("--destination")
        inventory_path = self._mapped_guest_path(role, option("--inventory"))
        source = Path(self.workspace_roots[role]).resolve(strict=True)
        if source_path != "/var/lib/cnb/work":
            raise ValueError("guest archive source differs from the bound native workspace")
        if not inventory_path.is_file() or inventory_path.is_symlink():
            raise ValueError("guest archive inventory must be the actual uploaded closed inventory")
        destination = self._mapped_guest_path(role, archive_path)
        helper_root = self._archive_paths()[1][role]
        staged_package = helper_root / "cloud_network_benchmark"
        for name in ("closed_archive.py", "guest_archive.py"):
            staged = staged_package / name
            if staged.is_symlink() or not staged.is_file():
                raise ValueError("guest archive execution requires the actual staged helper modules")
        guest_argv = [sys.executable, "-S", "-m", "cloud_network_benchmark.guest_archive",
            "--source", str(source), "--destination", str(destination),
            "--maximum-part-bytes", option("--maximum-part-bytes"),
            "--maximum-archive-bytes", option("--maximum-archive-bytes"),
            "--minimum-free-bytes", option("--minimum-free-bytes"),
            "--inventory", str(inventory_path)]
        completed = subprocess.run(guest_argv, cwd=helper_root.parent,
            env={"PATH": os.environ.get("PATH", ""), "PYTHONPATH": str(helper_root)},
            capture_output=True, text=True, timeout=request.timeout_seconds, check=False)
        now = self._now()
        return CommandResult(action_id=request.action_id,
            outcome="succeeded" if completed.returncode == 0 else "failed",
            started_at=now, finished_at=now, duration_seconds=0,
            exit_code=completed.returncode, stdout=completed.stdout[:16_384],
            stderr=completed.stderr[:16_384])

    def run(self, request):
        action = request.action_id
        if action.startswith("f02r-vm_") and action.endswith("-bundle-identity-preflight"):
            match = re.fullmatch(
                r"f02r-(vm_[ab])-(sockperf|iperf3)-bundle-identity-preflight", action)
            if match is None:
                raise ValueError("prebuilt identity preflight has an unexpected action identity")
            role, tool = match.groups()
            config = getattr(self, "cal_bootstrap_config", None)
            if config is None or config.prebuilt_bundle is None:
                raise ValueError("prebuilt identity preflight has no frozen bundle configuration")
            source = next((row for row in config.sources if row.tool == tool), None)
            if source is None:
                raise ValueError("prebuilt identity preflight tool is absent from the frozen bundle config")
            from cloud_network_benchmark.bootstrap import _identity_preflight_script
            expected = ["sh", "-c", _identity_preflight_script(source, config)]
            if shlex.split(request.argv[-1]) != expected:
                raise ValueError("prebuilt identity request differs from the frozen source and bundle selection")
            binary = f"{config.install_prefix}/bin/{tool}"
            marker = f"{config.install_prefix}/.f02r-{tool}.identity"
            # The fake guest begins with an empty cache. Preserve a conflict if
            # a prior fake action actually populated either selected path.
            cached_paths = self.remote_files.setdefault(role, {})
            stdout = ("present" if binary in cached_paths or marker in cached_paths
                else "missing")
            self.actions.append(action)
            return self._command_result(request, stdout=stdout)
        if action.startswith("f02r-vm_") and action.endswith("-prebuilt-verify-install"):
            match = re.fullmatch(r"f02r-(vm_[ab])-prebuilt-verify-install", action)
            if match is None:
                raise ValueError("prebuilt installer response has an unexpected action identity")
            self.actions.append(action)
            return self._command_result(request,
                stdout=self._prebuilt_install_response(request, match.group(1)))
        process_match = re.fullmatch(
            r"f02r-(?:vm_b-listener-process|ready-process)-(sockperf|iperf3)(?:-[0-9]+)?", action)
        if process_match is not None:
            self.actions.append(action)
            return self._command_result(request,
                stdout=self._selected_process_identity(request, process_match.group(1)))
        if action.startswith("f09-guest-run-"):
            result = super().run(request)
            if result.outcome == "succeeded" and self.guest_outcome:
                payload = json.loads(self.guest_outcome)
                self.guest_finished_at = datetime.fromisoformat(
                    payload["guest_finished_at"].replace("Z", "+00:00"))
            return result
        if action.startswith("f09-diagnostics-stop-"):
            self.actions.append(action)
            closed_at = self._producer_closure_time()
            return CommandResult(action_id=action, outcome="succeeded",
                started_at=closed_at, finished_at=closed_at, duration_seconds=0,
                exit_code=0, stdout=json.dumps({"state": "stopped",
                    "closed_at_utc": closed_at.isoformat()}), stderr="")
        if action.startswith("f09-listener-exit-"):
            self.actions.append(action)
            stamp = self._producer_closure_time(second_precision=True).strftime(
                "%a %Y-%m-%d %H:%M:%S UTC")
            now = self._now()
            return CommandResult(action_id=action, outcome="succeeded",
                started_at=now, finished_at=now, duration_seconds=0, exit_code=0,
                stdout=("LoadState=loaded\nActiveState=inactive\nMainPID=0\n"
                    f"InactiveEnterTimestamp={stamp}\n"), stderr="")
        if action == "f02r-vm_b-cloud-init" and self.azure_recoverable_cloud_init is not None:
            state = self.azure_recoverable_cloud_init
            with state["lock"]:
                if not state["results"]:
                    if shlex.split(request.argv[-1]) != ["cloud-init", "status", "--wait", "--format", "json"]:
                        raise ValueError("cloud-init request differs from the supported detailed-status command")
                    result = super().run(request)
                    status = json.loads(result.stdout)
                    warning = "synthetic Azure VM_B recoverable warning"
                    status["extended_status"] = "degraded done"
                    status["recoverable_errors"] = {"modules-final": [warning]}
                    status["modules-final"]["recoverable_errors"] = {"modules-final": [warning]}
                    result = result.model_copy(update={"outcome": "failed", "exit_code": 2,
                        "stdout": json.dumps(status, sort_keys=True)})
                    state["results"].append({"action_id": action,
                        "outcome": str(result.outcome), "exit_code": result.exit_code,
                        "stdout": result.stdout})
                    return result
        if not action.startswith("f09-guest-archive-"):
            return super().run(request)
        self.actions.append(action)
        actual_prefixes = (
            f"f09-guest-archive-mkdir-{self.deployment_id}-",
            f"f09-guest-archive-inventory-{self.deployment_id}-",
            f"f09-guest-archive-helper-{self.deployment_id}-",
            f"f09-guest-archive-{self.deployment_id}-",
        )
        if not action.startswith(actual_prefixes):
            raise ValueError("guest archive command belongs to another deployment")
        role = self._role_for_action(action)
        archives, helpers = self._archive_paths()
        if "-mkdir-" in action:
            if request.action_type != "ssh":
                raise ValueError("guest archive directory setup requires SSH")
            remote_script = shlex.split(request.argv[-1])
            script = remote_script[-1] if remote_script else ""
            helper_prefix = f"/tmp/cnb-guest-archive-{self.deployment_id}-{role}"
            archive_prefix = f"/tmp/cnb-closed-{self.deployment_id}-{role}"
            if helper_prefix not in script or archive_prefix not in script:
                raise ValueError("guest archive mkdir command lacks its exact role paths")
            if any(path.exists() or path.is_symlink() for path in (archives[role], helpers[role])):
                raise FileExistsError("guest archive roots must be new")
            helpers[role].mkdir(parents=True)
            archives[role].parent.mkdir(parents=True, exist_ok=True)
            return self._command_result(request)
        if request.action_type == "scp":
            return self._copy_to_guest(request, role)
        return self._create_guest_archive(request, role)

    def run_bounded_copy(self, request, destination, maximum_payload_bytes):
        if not request.action_id.startswith("f09-guest-part-"):
            return super().run_bounded_copy(request, destination, maximum_payload_bytes)
        action = request.action_id
        self.actions.append(action)
        self.archive_receive_ids.append(action)
        if (not action.startswith(f"f09-guest-part-{self.deployment_id}-")
                or request.action_type != "ssh" or request.argv[:2] != ["ssh", "-T"]
                or type(maximum_payload_bytes) is not int or maximum_payload_bytes <= 0):
            raise ValueError("bounded guest archive receive request is outside its exact deployment scope")
        role = self._role_for_action(action)
        vm = self.connection.vm_a if role == "vm_a" else self.connection.vm_b
        if request.argv[-2] != f"{vm.user}@{vm.host}":
            raise ValueError("bounded guest part endpoint differs from its actual role binding")
        remote_argv = shlex.split(request.argv[-1])
        if remote_argv[:2] != ["sh", "-c"] or len(remote_argv) != 3:
            raise ValueError("bounded guest part command must use the production sh -c script")
        script = remote_argv[2]
        match = re.search(r"exec 3< (.*?) \|\| exit 1;", script)
        if (match is None or BOUNDED_COPY_EOF_MARKER not in script
                or "os.read(3, 1)" not in script):
            raise ValueError("bounded guest part command lacks the actual EOF proof contract")
        bound = re.search(r"dd bs=65536 count=(\d+) iflag=count_bytes status=none", script)
        if bound is None or int(bound.group(1)) != maximum_payload_bytes:
            raise ValueError("bounded guest part script cap differs from the caller byte bound")
        guest_path = shlex.split(match.group(1))[0]
        source = self._mapped_guest_path(role, guest_path)
        root = self._archive_paths()[0][role].resolve(strict=True)
        if (not source.resolve(strict=True).is_relative_to(root)
                or source.is_symlink() or not source.is_file()):
            raise ValueError("bounded guest part source is outside the closed archive root")
        payload = source.read_bytes()
        if len(payload) != maximum_payload_bytes:
            return CommandResult(action_id=action, outcome="failed", started_at=self._now(),
                finished_at=self._now(), duration_seconds=0, exit_code=1,
                stdout="", stderr="guest archive part size differs from its frozen bound")
        target = Path(destination)
        with target.open("xb") as stream:
            stream.write(payload)
        return CommandResult(action_id=action, outcome="succeeded", started_at=self._now(),
            finished_at=self._now(), duration_seconds=0, exit_code=0, stdout="",
            stderr=BOUNDED_COPY_EOF_MARKER + "\n")
