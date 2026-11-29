"""Composed, credential-free qualification of the reduced operator path.

Every authority and provider receipt written here is explicitly synthetic and
exists only below pytest's temporary directory. It cannot authorize live use.
"""
from __future__ import annotations

import pytest

import hashlib
import json
import shutil
import subprocess
import copy
import io
import os
import sys
import threading
import time
import traceback
import itertools
from dataclasses import replace as dataclass_replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal, localcontext
from pathlib import Path
from types import SimpleNamespace


class _ThreadRoutedTextIO:
    """Route actual CLI output to the invoking test Popen adapter thread."""

    def __init__(self, fallback):
        self.fallback = fallback
        self.local = threading.local()

    def write(self, value):
        target = getattr(self.local, "target", self.fallback)
        return target.write(value)

    def flush(self):
        target = getattr(self.local, "target", self.fallback)
        return target.flush()

    def __getattr__(self, name):
        return getattr(self.fallback, name)


def _install_cli_output_routers(monkeypatch):
    import sys
    stdout = _ThreadRoutedTextIO(sys.stdout)
    stderr = _ThreadRoutedTextIO(sys.stderr)
    monkeypatch.setattr(sys, "stdout", stdout)
    monkeypatch.setattr(sys, "stderr", stderr)
    return stdout, stderr


class _ActualCliPopenBoundary:
    """Adapt known Python process starts to concurrent actual CLI threads."""

    def __init__(self, stdout_router, stderr_router, *, run_clock, original_popen,
            guest_execution_root):
        self.stdout_router = stdout_router
        self.stderr_router = stderr_router
        self.run_clock = run_clock
        self.original_popen = original_popen
        self.guest_execution_root = Path(guest_execution_root).resolve()
        self.processes = []
        self.guest_archive_commands = []
        self.lock = threading.Lock()
        self._pids = itertools.count(2_000_000_000)

    def _validate_guest_archive(self, command, *, cwd, stdout, stderr, kwargs):
        if (Path(command[0]).resolve() != Path(sys.executable).resolve()
                or command[1:4] != ["-S", "-m", "cloud_network_benchmark.guest_archive"]
                or len(command) != 16):
            raise AssertionError("guest archive subprocess command is outside its exact CLI shape")
        environment = kwargs.get("env")
        if (stdout != subprocess.PIPE or stderr != subprocess.PIPE
                or kwargs.get("stdin") is not None or kwargs.get("shell", False)
                or kwargs.get("executable") is not None
                or not isinstance(environment, dict)
                or set(environment) != {"PATH", "PYTHONPATH"}
                or environment["PATH"] != os.environ.get("PATH", "")):
            raise AssertionError("guest archive subprocess environment or pipes are not isolated")
        def confined(value, label, *, exists):
            path = Path(value)
            if not path.is_absolute() or path.as_posix() != value or ".." in path.parts:
                raise AssertionError(f"guest archive {label} path is not normalized and absolute")
            try:
                relative = path.relative_to(self.guest_execution_root)
            except ValueError as exc:
                raise AssertionError(f"guest archive {label} escaped the bounded synthetic root") from exc
            current = self.guest_execution_root
            for part in relative.parts:
                current /= part
                if current.is_symlink():
                    raise AssertionError(f"guest archive {label} path traverses a symlink")
            if exists and not current.exists():
                raise AssertionError(f"guest archive {label} path is absent")
            return current

        helper_root = confined(environment["PYTHONPATH"], "helper", exists=True)
        if (cwd is None or Path(cwd).resolve(strict=True) != helper_root.parent.resolve(strict=True)
                or not Path(cwd).resolve(strict=True).is_relative_to(self.guest_execution_root)):
            raise AssertionError("guest archive helper cwd escaped the bounded synthetic root")
        arguments = command[4:]
        flags = ("--source", "--destination", "--maximum-part-bytes",
            "--maximum-archive-bytes", "--minimum-free-bytes", "--inventory")
        if len(arguments) != 12 or any(arguments[index * 2] != flag
                for index, flag in enumerate(flags)):
            raise AssertionError("guest archive CLI arguments differ from the bounded command shape")
        options = {arguments[index]: arguments[index + 1]
            for index in range(0, len(arguments), 2)}
        source = confined(options["--source"], "source", exists=True)
        destination = confined(options["--destination"], "destination", exists=False)
        inventory = confined(options["--inventory"], "inventory", exists=True)
        if (inventory != helper_root / "closed-inventory.json"
                or not source.is_dir() or destination.exists() or not destination.parent.is_dir()
                or not inventory.is_file() or inventory.stat().st_size > 1_048_576):
            raise AssertionError("guest archive source, destination or inventory is not bounded synthetic input")
        try:
            part_limit = int(options["--maximum-part-bytes"])
            archive_limit = int(options["--maximum-archive-bytes"])
            free_limit = int(options["--minimum-free-bytes"])
        except ValueError as exc:
            raise AssertionError("guest archive byte limits must be integers") from exc
        if not 1 <= part_limit <= (1 << 32) - 1 or not 1 <= archive_limit <= (1 << 30) \
                or not 0 <= free_limit <= (1 << 30):
            raise AssertionError("guest archive byte limits exceed the synthetic bounds")
        package = helper_root / "cloud_network_benchmark"
        source_package = Path(__file__).resolve().parents[2] / "src" / "cloud_network_benchmark"
        if package.is_symlink() or not package.is_dir():
            raise AssertionError("guest archive staged package is absent or unsafe")
        for name in ("closed_archive.py", "guest_archive.py"):
            staged, checked_in = package / name, source_package / name
            if (staged.is_symlink() or checked_in.is_symlink() or not staged.is_file()
                    or not checked_in.is_file() or staged.stat().st_size > 1_048_576
                    or staged.read_bytes() != checked_in.read_bytes()):
                raise AssertionError("guest archive staged helper differs from the checkout source")
        self.guest_archive_commands.append(tuple(command))

    def __call__(self, command, *, cwd=None, stdout=None, stderr=None, **kwargs):
        command = list(command)
        try:
            module_index = command.index("-m")
            module = command[module_index + 1]
            arguments = command[module_index + 2:]
        except (ValueError, IndexError):
            executable = Path(command[0]).name if command else ""
            if executable in {"aws", "az", "gcloud", "terraform", "ssh", "scp"}:
                raise AssertionError(f"unexpected provider command escaped CommandRunner: {command!r}")
            return self.original_popen(command, cwd=cwd, stdout=stdout, stderr=stderr, **kwargs)
        if module == "cloud_network_benchmark.guest_archive":
            self._validate_guest_archive(command, cwd=cwd, stdout=stdout,
                stderr=stderr, kwargs=kwargs)
            return self.original_popen(command, cwd=cwd, stdout=stdout, stderr=stderr, **kwargs)
        if module not in {"cloud_network_benchmark", "cloud_network_benchmark.campaign_supervisor"}:
            raise AssertionError(f"unexpected Python subprocess module: {module!r}")
        if cwd is not None and Path(cwd).resolve() != Path.cwd().resolve():
            raise AssertionError(f"CLI cwd differs from the isolated candidate cwd: {cwd}")
        if stdout is None or not hasattr(stdout, "fileno"):
            raise AssertionError("known CLI subprocess requires the campaign's actual output log")
        output_fd = os.dup(stdout.fileno())
        output = os.fdopen(output_fd, "ab", buffering=0)
        process = SimpleNamespace(pid=next(self._pids), returncode=None, thread=None, command=command)

        def invoke():
            captured = io.StringIO()
            out_previous = getattr(self.stdout_router.local, "target", None)
            err_previous = getattr(self.stderr_router.local, "target", None)
            self.stdout_router.local.target = captured
            self.stderr_router.local.target = captured
            try:
                if module == "cloud_network_benchmark":
                    from cloud_network_benchmark.lifecycle_cli import main as lifecycle_main
                    if arguments[:1] != ["lifecycle"]:
                        raise AssertionError(f"unexpected top-level CLI subcommand: {arguments!r}")
                    process.returncode = lifecycle_main(arguments[1:], run_clock=self.run_clock)
                else:
                    from cloud_network_benchmark.campaign_supervisor import main as supervisor_main
                    from cloud_network_benchmark import campaign as campaign_module
                    production_driver = campaign_module.CampaignDriver
                    production_datetime = campaign_module.datetime
                    run_clock = self.run_clock

                    class ClockBoundCampaignDriver(production_driver):
                        def __init__(self, *driver_args, **driver_kwargs):
                            driver_kwargs.setdefault("clock", run_clock)
                            driver_kwargs.setdefault("sleep", run_clock.sleep)
                            super().__init__(*driver_args, **driver_kwargs)

                    class ClockBoundDateTimeMeta(type):
                        def __instancecheck__(cls, instance):
                            return isinstance(instance, production_datetime)

                    class ClockBoundDateTime(production_datetime, metaclass=ClockBoundDateTimeMeta):
                        @classmethod
                        def now(cls, tz=None):
                            value = run_clock.utc_now()
                            return value.astimezone(tz) if tz is not None else value.replace(tzinfo=None)

                    # The real detached CLI uses the same synthetic clock as
                    # the intercepted lifecycle CLI; production defaults stay
                    # untouched and both execute the production driver logic.
                    campaign_module.CampaignDriver = ClockBoundCampaignDriver
                    campaign_module.datetime = ClockBoundDateTime
                    try:
                        process.returncode = supervisor_main(arguments)
                    finally:
                        campaign_module.CampaignDriver = production_driver
                        campaign_module.datetime = production_datetime
            except BaseException:
                captured.write(traceback.format_exc())
                process.returncode = 1
            finally:
                process.output = captured.getvalue()
                try:
                    output.write(process.output.encode("utf-8"))
                    output.flush()
                finally:
                    output.close()
                    if out_previous is None:
                        del self.stdout_router.local.target
                    else:
                        self.stdout_router.local.target = out_previous
                    if err_previous is None:
                        del self.stderr_router.local.target
                    else:
                        self.stderr_router.local.target = err_previous

        process.thread = threading.Thread(target=invoke,
            name=f"offline-cli-{module.rsplit('.', 1)[-1]}", daemon=True)
        process.poll = lambda: process.returncode if not process.thread.is_alive() else None
        process.wait = lambda timeout=None: _join_process(process, timeout)
        with self.lock:
            self.processes.append(process)
        process.thread.start()
        return process

    def join_all(self, timeout: float = 150.0) -> None:
        for process in self.processes:
            process.thread.join(timeout)
            if process.thread.is_alive():
                raise TimeoutError("offline CLI adapter child did not stop within its bounded join")


def _join_process(process, timeout):
    process.thread.join(timeout)
    if process.thread.is_alive():
        raise TimeoutError("offline CLI adapter child did not stop within its bounded join")
    return process.returncode


def test_actual_cli_boundary_runs_only_bounded_staged_guest_archive(tmp_path, monkeypatch):
    root = tmp_path / "guest-execution"
    helper_root = root / "helpers" / "vm_a"
    package = helper_root / "cloud_network_benchmark"
    source = root / "work" / "vm_a"
    archive = root / "archives" / "vm_a"
    for path in (package, source / "measurements", archive.parent):
        path.mkdir(parents=True, exist_ok=True)
    native = source / "measurements" / "native.csv"
    native.write_bytes(b"synthetic native bytes\n")
    import hashlib
    import sys as system_module
    inventory = [{"path": "measurements/native.csv", "size_bytes": native.stat().st_size,
        "sha256": hashlib.sha256(native.read_bytes()).hexdigest()}]
    inventory_path = helper_root / "closed-inventory.json"
    inventory_path.write_text(json.dumps(inventory), encoding="utf-8")
    source_package = Path(__file__).resolve().parents[2] / "src" / "cloud_network_benchmark"
    for name in ("closed_archive.py", "guest_archive.py"):
        shutil.copyfile(source_package / name, package / name)
    stdout_router = _ThreadRoutedTextIO(io.StringIO())
    stderr_router = _ThreadRoutedTextIO(io.StringIO())
    original_popen = subprocess.Popen
    boundary = _ActualCliPopenBoundary(stdout_router, stderr_router, run_clock=None,
        original_popen=original_popen, guest_execution_root=root)
    monkeypatch.setattr(subprocess, "Popen", boundary)
    command = [system_module.executable, "-S", "-m", "cloud_network_benchmark.guest_archive",
        "--source", str(source), "--destination", str(archive),
        "--maximum-part-bytes", "4096", "--maximum-archive-bytes", "2097152",
        "--minimum-free-bytes", "0", "--inventory", str(inventory_path)]
    environment = {"PATH": os.environ.get("PATH", ""), "PYTHONPATH": str(helper_root)}
    completed = subprocess.run(command, cwd=helper_root.parent, env=environment,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=15, check=False)
    assert completed.returncode == 0, completed.stderr
    assert json.loads((archive / "manifest.json").read_text())["files"] == inventory
    assert len(boundary.guest_archive_commands) == 1

    escaped = list(command)
    escaped[escaped.index("--source") + 1] = str(tmp_path / "outside-source")
    with pytest.raises(AssertionError, match="escaped the bounded synthetic root"):
        boundary(escaped, cwd=helper_root.parent, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, env=environment, stdin=None, shell=False)
    with pytest.raises(AssertionError, match="unexpected provider command escaped"):
        boundary(["terraform", "version"], cwd=helper_root.parent,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE)


class _OriginalPlanReviewBoundary:
    """Disclose each actual saved plan and publish a distinct offline receipt."""

    def __init__(self, *, private_root, checkpoint_root, stdout_router):
        self.private_root = Path(private_root).resolve()
        self.checkpoint_root = Path(checkpoint_root).resolve()
        self.stdout_router = stdout_router
        self.stop_event = threading.Event()
        self.lock = threading.Lock()
        self.processed = set()
        self.disclosures = []
        self.errors = []
        self.thread = threading.Thread(target=self._watch,
            name="offline-original-plan-review", daemon=True)

    def start(self):
        self.checkpoint_root.mkdir(mode=0o700, parents=True, exist_ok=False)
        self.thread.start()

    def _stable_request(self, request_path):
        """Mirror the production watcher's two-identical-read publication check."""
        required = {"action_id", "root", "state", "state_sha256", "plan_sha256",
            "json_sha256", "variables_sha256", "source_sha256", "scope"}
        first_seen = time.time()
        hard_stop = first_seen + 120.0
        last_identity = None
        last_binding = None
        while not self.stop_event.is_set():
            if request_path.is_symlink() or not request_path.is_file():
                raise ValueError("original review request is not a regular file")
            try:
                stat = request_path.stat()
                payload = request_path.read_bytes()
                binding = json.loads(payload)
            except (OSError, json.JSONDecodeError, UnicodeDecodeError):
                binding = None
                stat = None
                payload = b""
            if isinstance(binding, dict) and required.issubset(binding):
                deadline = binding.get("review_deadline_utc_epoch")
                if isinstance(deadline, (int, float)) and not isinstance(deadline, bool):
                    from cloud_network_benchmark.terraform_plan import original_review_cutoff
                    cutoff = min(original_review_cutoff(request_path.parent, binding,
                        float(deadline)), hard_stop)
                    identity = (stat.st_mtime_ns, hashlib.sha256(payload).hexdigest())
                    if identity == last_identity:
                        return payload
                    last_identity, last_binding = identity, binding
                else:
                    cutoff = hard_stop
            else:
                cutoff = hard_stop
            if time.time() >= cutoff:
                if last_binding is not None:
                    return None
                raise TimeoutError("original review request did not become stable before its fixed cutoff")
            self.stop_event.wait(0.025)
        return None

    def _watch(self):
        while not self.stop_event.is_set():
            try:
                pending = list(self.private_root.rglob("review-request.json"))
                for request_path in pending:
                    resolved = request_path.resolve(strict=False)
                    with self.lock:
                        if resolved in self.processed:
                            continue
                    try:
                        if self._stable_request(request_path) is None:
                            with self.lock:
                                self.processed.add(resolved)
                            continue
                        with self.lock:
                            self.processed.add(resolved)
                        self._disclose_and_receipt(request_path)
                    except BaseException as exc:
                        with self.lock:
                            self.processed.add(resolved)
                            self.errors.append((str(request_path), exc))
            except BaseException as exc:
                with self.lock:
                    self.errors.append((str(self.private_root), exc))
            self.stop_event.wait(0.02)

    def _disclose_and_receipt(self, request_path):
        from cloud_network_benchmark import plan_disclosure, terraform_plan

        request_path = Path(request_path)
        if not request_path.resolve().is_relative_to(self.private_root):
            raise ValueError("review request is outside the actual stage-owned private roots")
        binding_bytes = request_path.read_bytes()
        binding = json.loads(binding_bytes)
        source_root = Path(binding["root"]).resolve(strict=True)
        if request_path.is_symlink() or not request_path.is_file():
            raise ValueError("synthetic reviewer accepts only an original regular request")
        deadline = binding.get("review_deadline_utc_epoch")
        if (isinstance(deadline, bool) or not isinstance(deadline, (int, float))
                or deadline <= 0):
            raise ValueError("original request has no finite source-bound review cutoff")
        original_cutoff = terraform_plan.original_review_cutoff(
            request_path.parent, binding, deadline)
        if original_cutoff > deadline:
            raise ValueError("computed original cutoff exceeds the producer's finite review deadline")
        label_material = binding_bytes + b"\0" + str(request_path.resolve()).encode("utf-8")
        label = hashlib.sha256(label_material).hexdigest()[:20]
        checkpoint = self.checkpoint_root / label
        output = io.StringIO()
        previous = getattr(self.stdout_router.local, "target", None)
        self.stdout_router.local.target = output
        try:
            published = plan_disclosure.disclose(
                roots=[request_path.parent.parent, source_root],
                checkpoint_root=checkpoint,
                deadline_epoch=original_cutoff,
                display_limit=32768,
                request_path=request_path,
            )
        finally:
            if previous is None:
                del self.stdout_router.local.target
            else:
                self.stdout_router.local.target = previous
        if len(published) != 1 or published[0].parent != checkpoint:
            raise ValueError("actual disclosure did not publish exactly one request checkpoint")
        manifest = json.loads((checkpoint / "manifest.json").read_text(encoding="utf-8"))
        if (manifest.get("format") != "cnb-plan-disclosure-v1"
                or len(manifest.get("entries", [])) != 1):
            raise ValueError("actual disclosure manifest is incomplete")
        entry = manifest["entries"][0]
        for relative, expected_hash in entry["file_sha256"].items():
            observed = (checkpoint / entry["entry_id"] / relative).read_bytes()
            if hashlib.sha256(observed).hexdigest() != expected_hash:
                raise ValueError(f"disclosed original plan artifact hash changed: {relative}")
        complete_path = checkpoint / entry["entry_id"] / "plan.complete.json"
        sections_path = checkpoint / entry["entry_id"] / "sections.json"
        if (not complete_path.is_file() or not sections_path.is_file()
                or json.loads(complete_path.read_bytes()) != json.loads((request_path.parent / "saved-plan.json").read_bytes())):
            raise ValueError("disclosure pages do not preserve the complete original saved JSON plan")
        page_text = output.getvalue()
        if not page_text or "human_review_required=true" not in page_text:
            raise ValueError("disclosure did not produce the full review pages and guarded receipt instruction")
        pages_path = checkpoint / entry["entry_id"] / "review-pages.txt"
        with pages_path.open("xb") as stream:
            os.chmod(pages_path, 0o600)
            stream.write(page_text.encode("utf-8"))
        request_hash = hashlib.sha256(binding_bytes).hexdigest()
        terraform_plan.record_operator_review(
            request_path.parent,
            request_hash,
            reviewer="SYNTHETIC OFFLINE REVIEWER (NOT A HUMAN APPROVAL)",
            inspection=("Offline fixture inspected the complete lossless disclosure pages, "
                "saved binary, JSON, variables, state and source bindings."),
            deadline_utc_epoch=original_cutoff,
        )
        with self.lock:
            self.disclosures.append({"request": str(request_path), "checkpoint": str(checkpoint),
                "request_sha256": request_hash, "pages_sha256": hashlib.sha256(
                    pages_path.read_bytes()).hexdigest(), "pages_bytes": pages_path.stat().st_size,
                "reviewer": "SYNTHETIC OFFLINE REVIEWER (NOT A HUMAN APPROVAL)"})

    def stop_and_join(self, timeout=30.0):
        self.stop_event.set()
        self.thread.join(timeout)
        if self.thread.is_alive():
            raise TimeoutError("plan reviewer did not stop within its bounded join")
        if self.errors:
            path, error = self.errors[0]
            raise AssertionError(f"actual disclosure/receipt failed for {path}: {type(error).__name__}: {error}")
        pending = [path for path in self.private_root.rglob("review-request.json")
            if not (path.parent / "accepted-review.json").is_file()]
        if pending:
            raise AssertionError(f"synthetic reviewer left original requests pending: {pending}")


def _synthetic_identity_command(argv, **kwargs):
    """Reply only to the exact read-only identity commands used by production."""
    command = tuple(argv)
    if command == ("aws", "sts", "get-caller-identity", "--output", "json", "--no-cli-pager"):
        return SimpleNamespace(returncode=0, stdout=json.dumps({"Account": "123456789012"}), stderr="")
    if command == ("az", "account", "show", "--output", "json", "--only-show-errors"):
        return SimpleNamespace(returncode=0, stdout=json.dumps({
            "id": "11111111-1111-1111-1111-111111111111",
            "tenantId": "22222222-2222-2222-2222-222222222222", "state": "Enabled"}), stderr="")
    if command == ("gcloud", "auth", "list", "--filter=status:ACTIVE", "--format=value(account)"):
        return SimpleNamespace(returncode=0, stdout="synthetic@example.invalid\n", stderr="")
    if command == ("gcloud", "config", "get-value", "project", "--quiet"):
        return SimpleNamespace(returncode=0, stdout="offline-project\n", stderr="")
    if command == ("gcloud", "auth", "application-default", "print-access-token"):
        assert kwargs.get("stdout") is subprocess.DEVNULL
        assert kwargs.get("stderr") is subprocess.DEVNULL
        return SimpleNamespace(returncode=0, stdout="", stderr="")
    raise AssertionError(f"unexpected identity command: {command!r}")


def _install_exact_temp_ledger_snapshot(source: Path, destination: Path, *, scope_id: str):
    """Create a real ledger lock, then install immutable bytes under that lock."""
    from cloud_network_benchmark.admission import BudgetLedger, load_cost_inputs, _release_ledger_lock
    destination.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    bootstrap = load_cost_inputs(Path(__file__).parents[1] / "fixtures/f11/cost-inputs.json")
    book = BudgetLedger(destination, scope_id=scope_id,
        utc_now=lambda: datetime.now(timezone.utc), monotonic_now=time.monotonic,
        controller_session_id="v2-pair-integration-temp-copy")
    book.initialize(bootstrap)
    raw = source.read_bytes()
    fd = book._lock()
    try:
        install = destination.with_name(destination.name + ".exact-install")
        with install.open("wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        install.chmod(0o600)
        os.replace(install, destination)
        destination.chmod(0o600)
    finally:
        _release_ledger_lock(fd)
    return book


def test_reduced_operator_chain_generates_and_activates_typed_draft(
        repository_root, tmp_path, monkeypatch, request):
    from cloud_network_benchmark import campaign_inputs
    from cloud_network_benchmark.campaign import CampaignDriver
    from cloud_network_benchmark.campaign_draft import create_draft_bundle, load_and_verify_draft
    from cloud_network_benchmark.campaign_inputs import activate_prepared_stage, prepare_stage
    from cloud_network_benchmark.campaign_identity import check_provider_identities
    from cloud_network_benchmark.config import resolve_campaign
    from cloud_network_benchmark.financial_controls import financial_binding
    from cloud_network_benchmark.lifecycle_runtime import (
        build_admission_request, load_initialized_campaign, load_runtime_config)
    from cloud_network_benchmark.admission import load_cost_inputs
    from cloud_network_benchmark.validation_profiles import ACCEPTANCE_PROFILE, FAILURE_PROFILE
    from tests.integration.test_campaign_admission import Clock, operator_settings
    from tests.financial_helpers import synthetic_finances, synthetic_o2_amendment
    from cloud_network_benchmark import financial_controls

    production_common_n = campaign_inputs._common_n
    production_binary_lookup = shutil.which
    settings = operator_settings(tmp_path, repository_root, monkeypatch)
    synthetic_cal_funding = copy.deepcopy(settings["pricing"]["funding"])
    native_history_source = os.environ.get("CNB_NATIVE_CLOSED_LEDGER_SNAPSHOT_PATH")
    native_history = native_history_source is not None
    v2_pair_reuse_temp = os.environ.get("CNB_V2_PAIR_REUSE_TEMP_TEST") == "1"
    o32_current_history_temp = os.environ.get("CNB_O32_CURRENT_HISTORY_TEMP_TEST") == "1"
    machine_plan_mode = os.environ.get("CNB_S1S3_MACHINE_PLAN_TEMP_TEST") == "1"
    standing_first_allocation_temp = os.environ.get(
        "CNB_STANDING_FIRST_ALLOCATION_TEMP_TEST") == "1"
    standing_corrected_temp = os.environ.get(
        "CNB_STANDING_CORRECTED_TEMP_TEST") == "1"
    standing_first_allocation_temp = standing_first_allocation_temp or standing_corrected_temp
    standing_external_source_path = os.environ.get("CNB_STANDING_ALLOCATION_SOURCE_PATH")
    standing_external_source_sha256 = os.environ.get("CNB_STANDING_ALLOCATION_SOURCE_SHA256")
    standing_quote_path = os.environ.get("CNB_STANDING_QUOTE_SOURCE_PATH")
    standing_quote_sha256 = os.environ.get("CNB_STANDING_QUOTE_SOURCE_SHA256")
    standing_fx_path = os.environ.get("CNB_STANDING_FX_SOURCE_PATH")
    standing_fx_sha256 = os.environ.get("CNB_STANDING_FX_SOURCE_SHA256")
    standing_external_liability_path = os.environ.get("CNB_STANDING_EXTERNAL_SOURCE_PATH")
    standing_external_liability_sha256 = os.environ.get("CNB_STANDING_EXTERNAL_SOURCE_SHA256")
    standing_continue_chain = os.environ.get(
        "CNB_STANDING_FIRST_ALLOCATION_CONTINUE_CHAIN") == "1"
    o32_total_ceiling_source_path = os.environ.get("CNB_O32_TOTAL_CEILING_SOURCE_PATH")
    if sum((v2_pair_reuse_temp, o32_current_history_temp,
            standing_first_allocation_temp)) > 1:
        raise AssertionError("pair-reuse, O32-current, and standing-current TEMP modes are mutually exclusive")
    if v2_pair_reuse_temp and not native_history:
        raise AssertionError("strict v2 pair reuse qualification requires the exact native closed ledger")
    if o32_current_history_temp and not native_history:
        raise AssertionError("O32 current-history TEMP proof requires the exact native closed1007 ledger")
    if standing_first_allocation_temp and not native_history:
        raise AssertionError("standing first-allocation TEMP proof requires a native closed ledger")
    if standing_corrected_temp and not (standing_external_source_path
            and standing_external_source_sha256):
        raise AssertionError("corrected standing TEMP proof requires the exact allocation Source path and SHA-256")
    if standing_corrected_temp and not all((standing_quote_path, standing_quote_sha256,
            standing_fx_path, standing_fx_sha256, standing_external_liability_path,
            standing_external_liability_sha256)):
        raise AssertionError("corrected standing TEMP proof requires hash-pinned current quote, FX, and external-liability Sources")
    if standing_continue_chain and not standing_first_allocation_temp:
        raise AssertionError("standing full-chain continuation requires standing first-allocation TEMP mode")
    native_history_bytes = None
    native_funding_base = None
    native_funding_totals = None
    standing_production_consumed = None
    continuation_source_path = os.environ.get("CNB_O3_CONTINUATION_SOURCE_PATH")
    guard_correction_path = os.environ.get("CNB_O3_LEGACY_USD_GUARD_SOURCE_PATH")
    retry_cap_removal_path = os.environ.get("CNB_O4_RETRY_CAP_REMOVAL_SOURCE_PATH")
    o9_resume_source_path = os.environ.get("CNB_O9_RESUME_SOURCE_PATH")
    o9_budget_amendment_path = os.environ.get("CNB_O9_BUDGET_AMENDMENT_SOURCE_PATH")
    o9_timing_proposal_path = os.environ.get("CNB_O9_TIMING_PROPOSAL_SOURCE_PATH")
    o21_timing_proposal_path = os.environ.get("CNB_O21_TIMING_SOURCE_PATH")
    o22_timing_proposal_path = os.environ.get("CNB_O22_TIMING_SOURCE_PATH")
    o22_timing_proposal_sha256 = os.environ.get("CNB_O22_TIMING_SOURCE_SHA256")
    v2_predecessor_price_checked_on = None
    v2_predecessor_price_checked_at = None
    o16_ceiling_amendment_path = os.environ.get("CNB_O16_BUDGET_AMENDMENT_SOURCE_PATH")
    o9_mode = all((o9_resume_source_path, o9_budget_amendment_path, o9_timing_proposal_path))
    o21_mode = bool(o21_timing_proposal_path)
    o22_mode = bool(o22_timing_proposal_path or o22_timing_proposal_sha256)
    if o22_mode and (not o22_timing_proposal_path or not o22_timing_proposal_sha256):
        raise AssertionError("native O22 timing qualification requires its exact Source path and SHA-256")
    if o21_mode and o22_mode:
        raise AssertionError("native O21 and O22 timing sources cannot be combined")
    if o32_current_history_temp or standing_first_allocation_temp:
        if not o22_mode or not o32_total_ceiling_source_path:
            raise AssertionError("O32/standing current-history qualification requires exact O22 and O32 sources")
        o32_source_path = Path(o32_total_ceiling_source_path)
        if (not o32_source_path.is_absolute() or o32_source_path.is_symlink()
                or not o32_source_path.is_file()
                or hashlib.sha256(o32_source_path.read_bytes()).hexdigest()
                   != financial_controls._O32_TOTAL_CEILING_AMENDMENT_SHA256):
            raise AssertionError("native O32 source differs from its exact SHA-256 pin")
    native_history_sha256 = None
    o9_native_history = False
    o16_native_history = False
    standing_candidate_costs = None
    standing_review_evidence = None
    standing_snapshot_source_bytes = None
    standing_external_payload = None
    if native_history:
        snapshot_path = Path(native_history_source)
        if (not snapshot_path.is_absolute() or snapshot_path.is_symlink()
                or not snapshot_path.is_file()):
            raise AssertionError("native O3 history snapshot must be an existing absolute non-symlink file")
        native_history_bytes = snapshot_path.read_bytes()
        native_history_sha256 = hashlib.sha256(native_history_bytes).hexdigest()
        if (o32_current_history_temp and native_history_sha256
                != "3926bbb351b73935a8a9f0a273b2b58146a25c7db552e229b10ff1f0935d7e21"):
            raise AssertionError("O32 current-history TEMP proof requires exact closed1007 history")
        if (standing_first_allocation_temp and not standing_corrected_temp
                and native_history_sha256
                != "278832a76f5dc2a688b5cbc889c88d4d01b4f256657e56aa841abe4b60200849"):
            raise AssertionError("standing first-allocation TEMP proof requires exact closed1016 history")
        if standing_corrected_temp:
            source_path = Path(standing_external_source_path)
            if (not source_path.is_absolute() or source_path.is_symlink()
                    or not source_path.is_file()
                    or hashlib.sha256(source_path.read_bytes()).hexdigest()
                       != standing_external_source_sha256):
                raise AssertionError("corrected standing allocation Source path or digest is invalid")
            source_payload = json.loads(source_path.read_text(encoding="utf-8"))
            if source_payload.get("current_closed_ledger") != {
                    "revision": json.loads(native_history_bytes).get("revision"),
                    "sha256": native_history_sha256}:
                raise AssertionError("corrected standing Source does not bind the supplied exact ledger snapshot")
            standing_external_payload = source_payload
        if v2_pair_reuse_temp and native_history_sha256 != "92d6a986f328ada01784424bc689f3063f46d3da5ce85d5e71e020ec619d3be7":
            raise AssertionError("v2 pair reuse TEMP proof requires the exact O26-corrected closed991 snapshot")
        if (native_history_sha256 ==
                "88e195c7535c5bacaa3c1e5a5b760539116c57bbacfff4ef2497513f789cd96c"
                and not o22_mode):
            raise AssertionError("the closed-885 history snapshot is reserved for the pinned O22 timing mode")
        if (native_history_sha256 ==
                "9c349c4a3d90ee2e77271a5bfcc7bb639d4fe70f2e568abe90eeb9d225a83024"
                and not o22_mode):
            raise AssertionError("the closed-901 history snapshot is reserved for the pinned O22 timing mode")
        if (native_history_sha256 ==
                "d3f43df4a9af7755f08628b64dce5e0aa646cad00a771f3bd5ebc7558ba9bc54"
                and not o22_mode):
            raise AssertionError("the closed-916 history snapshot is reserved for the pinned O22 timing mode")
        if (native_history_sha256 ==
                "cfb022017544a414de8450b6a2a84a805c5d1a4def57b1ae9b51da839d24139d"
                and not o22_mode):
            raise AssertionError("the closed-931 history snapshot is reserved for the pinned O22 timing mode")
        o9_native_history = native_history_sha256 in {
            "acd22f1eb13de85c24774e8d534a5298b34eadfeb816f76e1c73dfdbd2c9a3db",
            "65ef76ee8d7977ad32619d585cd7c008b362c3894e106aacc996afcd1a96af16",
            "0fb346ee59752657c65b83d448fc27699fe2b729f63776e7281c8477542d5252",
            "bdb731107cb262661829cf159b128e1838150713393745d183f06555b370d86c",
            "88e195c7535c5bacaa3c1e5a5b760539116c57bbacfff4ef2497513f789cd96c",
            "9c349c4a3d90ee2e77271a5bfcc7bb639d4fe70f2e568abe90eeb9d225a83024",
            "d3f43df4a9af7755f08628b64dce5e0aa646cad00a771f3bd5ebc7558ba9bc54",
            "cfb022017544a414de8450b6a2a84a805c5d1a4def57b1ae9b51da839d24139d",
            "92d6a986f328ada01784424bc689f3063f46d3da5ce85d5e71e020ec619d3be7",
            "3926bbb351b73935a8a9f0a273b2b58146a25c7db552e229b10ff1f0935d7e21",
            "278832a76f5dc2a688b5cbc889c88d4d01b4f256657e56aa841abe4b60200849"}
        o16_native_history = native_history_sha256 in {
            "65ef76ee8d7977ad32619d585cd7c008b362c3894e106aacc996afcd1a96af16",
            "0fb346ee59752657c65b83d448fc27699fe2b729f63776e7281c8477542d5252",
            "bdb731107cb262661829cf159b128e1838150713393745d183f06555b370d86c",
            "88e195c7535c5bacaa3c1e5a5b760539116c57bbacfff4ef2497513f789cd96c",
            "9c349c4a3d90ee2e77271a5bfcc7bb639d4fe70f2e568abe90eeb9d225a83024",
            "d3f43df4a9af7755f08628b64dce5e0aa646cad00a771f3bd5ebc7558ba9bc54",
            "cfb022017544a414de8450b6a2a84a805c5d1a4def57b1ae9b51da839d24139d",
            "92d6a986f328ada01784424bc689f3063f46d3da5ce85d5e71e020ec619d3be7",
            "3926bbb351b73935a8a9f0a273b2b58146a25c7db552e229b10ff1f0935d7e21",
            "278832a76f5dc2a688b5cbc889c88d4d01b4f256657e56aa841abe4b60200849"}
        if standing_corrected_temp:
            # The corrected Source has already matched this exact snapshot's
            # revision and digest above; preserve old allowlists otherwise.
            o9_native_history = o16_native_history = True
        if o9_mode and not (o9_native_history or o16_native_history):
            raise AssertionError("O9 sources are qualified only against immutable closed-702, closed-801, or closed-810 history")
        if (o32_current_history_temp or standing_first_allocation_temp) and (
                not o9_mode or not o16_native_history):
            if not standing_corrected_temp:
                raise AssertionError("current-history funding qualification requires the exact O9 and O16 source chain")
        if (not standing_corrected_temp and native_history_sha256 not in {
                "607c3419063ed7ffca718b59b6aa7217c84e49e0103aad9f4ecb83947bef168c",
                "497e552e6eab32822cffcf4ad857616d3693b04492a45c87d3e50160d6b5513e",
                "acd22f1eb13de85c24774e8d534a5298b34eadfeb816f76e1c73dfdbd2c9a3db",
                "65ef76ee8d7977ad32619d585cd7c008b362c3894e106aacc996afcd1a96af16",
                "0fb346ee59752657c65b83d448fc27699fe2b729f63776e7281c8477542d5252",
                "bdb731107cb262661829cf159b128e1838150713393745d183f06555b370d86c",
                "88e195c7535c5bacaa3c1e5a5b760539116c57bbacfff4ef2497513f789cd96c",
                "9c349c4a3d90ee2e77271a5bfcc7bb639d4fe70f2e568abe90eeb9d225a83024",
                "d3f43df4a9af7755f08628b64dce5e0aa646cad00a771f3bd5ebc7558ba9bc54",
                "cfb022017544a414de8450b6a2a84a805c5d1a4def57b1ae9b51da839d24139d",
                "92d6a986f328ada01784424bc689f3063f46d3da5ce85d5e71e020ec619d3be7",
                "3926bbb351b73935a8a9f0a273b2b58146a25c7db552e229b10ff1f0935d7e21",
                "278832a76f5dc2a688b5cbc889c88d4d01b4f256657e56aa841abe4b60200849"}):
            raise AssertionError("native O3 history snapshot differs from the reviewed closed-ledger pin")
        copied_ledger_path = Path(settings["ledger"]["path"])
        if copied_ledger_path.resolve() == snapshot_path.resolve() or copied_ledger_path.exists():
            raise AssertionError("native O3 snapshot must be copied into a fresh temporary ledger path")
        copied_ledger_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        settings["ledger"]["scope_id"] = "thesis-primary"
        if not continuation_source_path or not guard_correction_path:
            raise AssertionError("native O3 history qualification requires both genuine continuation and guard-correction sources")
        if (native_history_sha256 == "497e552e6eab32822cffcf4ad857616d3693b04492a45c87d3e50160d6b5513e"
                and not retry_cap_removal_path):
            raise AssertionError("native closed-645 history qualification requires the genuine O4 cap-removal source")
        if (native_history_sha256 == "acd22f1eb13de85c24774e8d534a5298b34eadfeb816f76e1c73dfdbd2c9a3db"
                and (not retry_cap_removal_path or not o9_mode)):
            raise AssertionError("native closed-702 qualification requires exact O4 and O9 sources")
        if (o16_native_history and (not retry_cap_removal_path or not o9_mode
                or not o16_ceiling_amendment_path)):
            raise AssertionError("native closed-801/810 qualification requires exact O4, O9 and O16 sources")
        if o21_mode and (not o9_mode or not o16_native_history
                or native_history_sha256 != "bdb731107cb262661829cf159b128e1838150713393745d183f06555b370d86c"):
            raise AssertionError("native successor timing qualification requires exact O9/O16 sources and immutable closed-870 history")
        if o22_mode and (not o9_mode or not o16_native_history
                or (not standing_corrected_temp and native_history_sha256 not in {
                    "88e195c7535c5bacaa3c1e5a5b760539116c57bbacfff4ef2497513f789cd96c",
                    "9c349c4a3d90ee2e77271a5bfcc7bb639d4fe70f2e568abe90eeb9d225a83024",
                    "d3f43df4a9af7755f08628b64dce5e0aa646cad00a771f3bd5ebc7558ba9bc54",
                    "cfb022017544a414de8450b6a2a84a805c5d1a4def57b1ae9b51da839d24139d",
                "92d6a986f328ada01784424bc689f3063f46d3da5ce85d5e71e020ec619d3be7",
                "3926bbb351b73935a8a9f0a273b2b58146a25c7db552e229b10ff1f0935d7e21",
                "278832a76f5dc2a688b5cbc889c88d4d01b4f256657e56aa841abe4b60200849"})):
            raise AssertionError("native O22 timing qualification requires exact O9/O16 sources and immutable closed-885/901/916/931 history")
        continuation_path = Path(continuation_source_path)
        continuation_sha256 = "3d30cf5eeb0b59714ffca6fd91cb315e87e9ae68caa232a11282e71d3d9ed49e"
        guard_path = Path(guard_correction_path)
        guard_sha256 = "1d273f0a82aafa5f9aa92a5dd8a021d4a5582fb3963a2b76acadff4e8d9e9228"
        if (not continuation_path.is_absolute() or continuation_path.is_symlink()
                or not continuation_path.is_file()
                or hashlib.sha256(continuation_path.read_bytes()).hexdigest() != continuation_sha256
                or not guard_path.is_absolute() or guard_path.is_symlink()
                or not guard_path.is_file()
                or hashlib.sha256(guard_path.read_bytes()).hexdigest() != guard_sha256):
            raise AssertionError("native O3 source pins differ from reviewed bytes")
        settings["pricing"]["continuation_authorization"] = {
            "path": str(continuation_path), "sha256": continuation_sha256}
        settings["pricing"]["legacy_usd_guard_correction"] = {
            "path": str(guard_path), "sha256": guard_sha256}
        if retry_cap_removal_path:
            retry_cap_path = Path(retry_cap_removal_path)
            retry_cap_sha256 = "d42f4e3c76454e5946f73483d57d37c22a88d90e03595701b03c806c4cadf576"
            if (not retry_cap_path.is_absolute() or retry_cap_path.is_symlink()
                    or not retry_cap_path.is_file()
                    or hashlib.sha256(retry_cap_path.read_bytes()).hexdigest() != retry_cap_sha256):
                raise AssertionError("native O4 retry-cap removal source differs from its reviewed byte pin")
            settings["pricing"]["continuation_exposure_amendment"] = {
                "path": str(retry_cap_path), "sha256": retry_cap_sha256}
        if o9_mode:
            o9_sources = [
                (o9_resume_source_path, "c57cb62fc9da244d828b0bdc709a3a8676d0b9bc3ad4f1d595ecf086f8800c49"),
                (o9_budget_amendment_path, "410ce512289aefcd8cb1bf54fa9453d76d726d191937596b9c44e294a5b4dd41"),
                (o9_timing_proposal_path, "ec371e378160ae644cc6c3eee85166749a7c9bcb0f602b1c92e802ee522949b6"),
            ]
            for path, expected_sha in o9_sources:
                source = Path(path)
                if (not source.is_absolute() or source.is_symlink() or not source.is_file()
                        or hashlib.sha256(source.read_bytes()).hexdigest() != expected_sha):
                    raise AssertionError("native O9 source bytes differ from their reviewed pins")
            settings["pricing"].update({
                "continuation_resume_source": {"path": o9_resume_source_path,
                    "sha256": "c57cb62fc9da244d828b0bdc709a3a8676d0b9bc3ad4f1d595ecf086f8800c49"},
                "continuation_budget_amendment": {"path": o9_budget_amendment_path,
                    "sha256": "410ce512289aefcd8cb1bf54fa9453d76d726d191937596b9c44e294a5b4dd41"},
                "continuation_timing_proposal": {"path": o9_timing_proposal_path,
                    "sha256": "ec371e378160ae644cc6c3eee85166749a7c9bcb0f602b1c92e802ee522949b6"},
            })
        if o21_mode:
            o21_path = Path(o21_timing_proposal_path)
            o21_sha256 = financial_controls._O21_TIMING_PROPOSAL_SHA256
            if (financial_controls._O21_TIMING_UNBOUND
                    or not o21_path.is_absolute() or o21_path.is_symlink()
                    or not o21_path.is_file()
                    or hashlib.sha256(o21_path.read_bytes()).hexdigest() != o21_sha256):
                raise AssertionError("native O21 timing source differs from its exact production pin")
            o21_payload = json.loads(o21_path.read_text(encoding="utf-8"))
            quote_source = o21_payload.get("fresh_price_readback", {})
            if not isinstance(quote_source, dict) or set(quote_source) != {"path", "sha256"}:
                raise AssertionError("native O21 timing source lacks its exact fresh quote binding")
            quote_path = Path(quote_source["path"])
            if (not quote_path.is_absolute() or quote_path.is_symlink()
                    or not quote_path.is_file()
                    or hashlib.sha256(quote_path.read_bytes()).hexdigest() != quote_source["sha256"]):
                raise AssertionError("native O21 fresh quote differs from its timing-source binding")
            settings["pricing"].update({
                "continuation_timing_proposal": {"path": str(o21_path), "sha256": o21_sha256},
                "fresh_readback_path": str(quote_path),
                "fresh_readback_sha256": quote_source["sha256"],
                # The offline boundary still uses the fixed synthetic unit
                # amounts; the source identity is the genuine quote receipt.
                "source": str(quote_path),
            })
        if o22_mode:
            o22_path = Path(o22_timing_proposal_path)
            if (not o22_path.is_absolute() or o22_path.is_symlink() or not o22_path.is_file()
                    or hashlib.sha256(o22_path.read_bytes()).hexdigest() != o22_timing_proposal_sha256):
                raise AssertionError("native O22 timing Source differs from its externally pinned bytes")
            o22_payload = json.loads(o22_path.read_text(encoding="utf-8"))
            quote_source = o22_payload.get("fresh_price_readback", {})
            if not isinstance(quote_source, dict) or set(quote_source) != {"path", "sha256"}:
                raise AssertionError("native O22 timing Source lacks its exact fresh quote binding")
            quote_path = Path(quote_source["path"])
            if (not quote_path.is_absolute() or quote_path.is_symlink() or not quote_path.is_file()
                    or hashlib.sha256(quote_path.read_bytes()).hexdigest() != quote_source["sha256"]):
                raise AssertionError("native O22 fresh quote differs from its timing-Source binding")
            if standing_corrected_temp:
                requested_quote_path = Path(standing_quote_path)
                if (not requested_quote_path.is_absolute() or requested_quote_path.is_symlink()
                        or not requested_quote_path.is_file()
                        or hashlib.sha256(requested_quote_path.read_bytes()).hexdigest()
                           != standing_quote_sha256
                        or requested_quote_path != quote_path
                        or standing_quote_sha256 != quote_source["sha256"]):
                    raise AssertionError("current standing quote Source differs from the timing Source binding")
                quote_payload = json.loads(requested_quote_path.read_text(encoding="utf-8"))
                quote_completed = datetime.fromisoformat(
                    quote_payload["completed_at_utc"].replace("Z", "+00:00"))
                v2_predecessor_price_checked_on = quote_completed.astimezone(
                    timezone.utc).date().isoformat()
                v2_predecessor_price_checked_at = quote_completed.astimezone(
                    timezone.utc).isoformat()
            elif v2_pair_reuse_temp or o32_current_history_temp or standing_first_allocation_temp:
                quote_payload = json.loads(quote_path.read_text(encoding="utf-8"))
                quote_completed = datetime.fromisoformat(
                    quote_payload["completed_at_utc"].replace("Z", "+00:00"))
                quote_checked_on = quote_completed.astimezone(timezone.utc).date().isoformat()
                predecessor_card_path = Path(
                    "/u/halle/brek/home_at/cnb/private/pre-day-release-20261122/"
                    "fixed-batch-KoPvIO/protected-compact/"
                    "overnight-acceptance-O30-20261128/financial-authorization-O30-01.json")
                predecessor_card_sha256 = (
                    "03459f155b938465d034f09e14a638f8af42b85ece14e08b6a919ecf78b62b6f")
                if (predecessor_card_path.is_symlink() or not predecessor_card_path.is_file()
                        or hashlib.sha256(predecessor_card_path.read_bytes()).hexdigest()
                           != predecessor_card_sha256):
                    raise AssertionError(
                        "native O30 authorization differs from its exact retained byte pin")
                predecessor_card = json.loads(
                    predecessor_card_path.read_text(encoding="utf-8"))
                predecessor_checked_at = datetime.fromisoformat(
                    predecessor_card["price"]["checked_at"].replace("Z", "+00:00"))
                if (predecessor_checked_at.astimezone(timezone.utc).date().isoformat()
                        != quote_checked_on
                        or quote_completed.astimezone(timezone.utc).date().isoformat()
                           != quote_checked_on):
                    raise AssertionError(
                        "retained O30 price date differs from the exact O22 fresh quote")
                v2_predecessor_price_checked_on = quote_checked_on
                v2_predecessor_price_checked_at = predecessor_checked_at.isoformat()
            settings["pricing"].update({
                "continuation_timing_proposal": {"path": str(o22_path),
                    "sha256": o22_timing_proposal_sha256},
                "fresh_readback_path": str(quote_path),
                "fresh_readback_sha256": quote_source["sha256"],
                "source": str(quote_path),
            })
        if o16_native_history:
            ceiling_path = Path(o16_ceiling_amendment_path)
            ceiling_sha256 = "7c2e23e5542316ab6e53e000595542af9912d3887d6ac340e11321e2a6c781c5"
            if (not ceiling_path.is_absolute() or ceiling_path.is_symlink()
                    or not ceiling_path.is_file()
                    or hashlib.sha256(ceiling_path.read_bytes()).hexdigest() != ceiling_sha256):
                raise AssertionError("native O16 ceiling source differs from its reviewed byte pin")
            settings["pricing"]["continuation_ceiling_amendment"] = {
                "path": str(ceiling_path), "sha256": ceiling_sha256}
        if o32_current_history_temp or standing_first_allocation_temp:
            settings["pricing"]["continuation_total_ceiling_amendment"] = {
                "path": str(o32_source_path),
                "sha256": financial_controls._O32_TOTAL_CEILING_AMENDMENT_SHA256}
        retained = json.loads(native_history_bytes)
        if v2_pair_reuse_temp:
            # Predict the post-reuse reservation accounting in exactly the order
            # used by the production reconciliation API. Then add its consumed
            # total to the sequentially restored free balance at high local
            # precision so the source encodes that same balance without rounding.
            from cloud_network_benchmark.v2_precreation_pair import PAIR as V2_PAIR
            funding_buckets = ("primary", "replacements", "tax", "uncertainty")
            original_free = {bucket: Decimal(retained.get("funding_remaining", {}).get(bucket, "0"))
                for bucket in funding_buckets}
            expected_post_reuse_free = dict(original_free)
            post_reuse_reservations = copy.deepcopy(retained["reservations"])
            reusable_by_bucket = dict.fromkeys(funding_buckets, Decimal("0"))
            for member in V2_PAIR:
                row = post_reuse_reservations[member["reservation_id"]]
                allocations = row.get("funding_moves", {})
                for bucket, amount in allocations.items():
                    amount_decimal = Decimal(str(amount))
                    reusable_by_bucket[bucket] = reusable_by_bucket.get(bucket, Decimal("0")) + amount_decimal
                    expected_post_reuse_free[bucket] = Decimal(str(expected_post_reuse_free.get(bucket, "0"))) + amount_decimal
                row["released_by_bucket"] = {
                    bucket: str(Decimal(str(row.get("released_by_bucket", {}).get(bucket, "0")))
                        + Decimal(str(amount)))
                    for bucket, amount in allocations.items()}
            expected_post_reuse_consumed = dict.fromkeys(funding_buckets, Decimal("0"))
            for record in post_reuse_reservations.values():
                for bucket, amount in record.get("funding_moves", {}).items():
                    released = Decimal(record.get("released_by_bucket", {}).get(bucket, "0"))
                    expected_post_reuse_consumed[bucket] = expected_post_reuse_consumed.get(
                        bucket, Decimal("0")) + max(Decimal(amount) - released, Decimal("0"))
            if any(amount < 0 for amount in expected_post_reuse_consumed.values()):
                raise AssertionError("v2 restored funding exceeds source-backed consumed commitments")
            with localcontext() as decimal_context:
                decimal_context.prec = 80
                native_funding_base = {bucket: expected_post_reuse_free[bucket]
                    + expected_post_reuse_consumed[bucket] for bucket in funding_buckets}
        else:
            consumed = {}
            for record in retained["reservations"].values():
                for bucket, amount in record.get("funding_moves", {}).items():
                    released = Decimal(record.get("released_by_bucket", {}).get(bucket, "0"))
                    consumed[bucket] = consumed.get(bucket, Decimal("0")) + max(
                        Decimal(amount) - released, Decimal("0"))
            native_funding_base = {
                bucket: Decimal(retained.get("funding_remaining", {}).get(bucket, "0"))
                    + consumed.get(bucket, Decimal("0"))
                for bucket in ("primary", "replacements", "tax", "uncertainty")}
    # Northern-region image selection is source-bound in this reduced profile;
    # use an explicitly synthetic canonical-shaped value at the input layer.
    settings["providers"]["aws"]["ami_ids"]["eu-north-1"] = "ami-0123456789abcdef0"
    # Capsules bind their manifests and result roots beneath the selected
    # repository root. Keep that complete tree in this private candidate and
    # scope cleanup to this unique test-owned subtree.
    isolated_results = Path(repository_root) / "results"
    if isolated_results.is_symlink() or not isolated_results.is_dir():
        raise AssertionError("isolated candidate results root must be an existing real repository directory")
    settings["results_root"] = str(isolated_results)
    from tests.support.reduced_archive_protocol import synthetic_archive_sink_settings
    settings["archive_sink"] = synthetic_archive_sink_settings(tmp_path / "synthetic-archive-inputs")
    settings["archive_sink"]["restore_path"] = str(tmp_path / "synthetic-archive-restore")
    Path(settings["archive_sink"]["restore_path"]).mkdir(mode=0o700)
    # Keep the synthetic quoted result-transfer envelope large enough for the
    # actual closed native archives while retaining the production byte debit.
    for category in settings["pricing"]["result_transfer"].values():
        for transfer in category.values():
            transfer["payload_limit_bytes"] = 16 * 1024 * 1024
            transfer["protocol_overhead_allowance_bytes"] = 1024 * 1024
    settings["providers"]["azure"]["subscription_id"] = "188a5848-76fb-4d57-8f2a-32c09284d486"
    # Azure's real runtime DTO parses SSH key material. Use a structurally
    # valid synthetic Ed25519 key for the local factory fixture.
    Path(settings["providers"]["azure"]["ssh_public_key_path"]).write_text(
        "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIE9F4huSqss0wx3n6f5+WJiEpePM3oXTbuOzBLRR5NCc offline-test-only\n")
    # Retain the real production common-N and identity validators. Only their
    # external identity command boundary and executable-presence lookup receive
    # deterministic local responses.
    monkeypatch.setattr(campaign_inputs, "_common_n", production_common_n)
    monkeypatch.setattr(campaign_inputs, "check_provider_identities",
        lambda providers: check_provider_identities(providers, run=_synthetic_identity_command))
    monkeypatch.setattr(campaign_inputs.shutil, "which",
        lambda name: f"/synthetic-offline-bin/{name}" if name in
            {"terraform", "aws", "az", "gcloud", "ssh", "scp"} else production_binary_lookup(name))
    for key in ("paid_acceptance", "calibration_authorized", "common_n",
                "diagnostic_day_authorized", "study_window"):
        settings["approvals"].pop(key, None)

    # Keep the synthetic authorization inside its selected source-bound window;
    # no wall-clock time is used as a live readiness or dispatch claim.
    now = (datetime.now(timezone.utc).replace(microsecond=0)
           if native_history and (o9_mode or o22_mode)
           else datetime(2026, 11, 26, 22, 0, tzinfo=timezone.utc))
    monkeypatch.setattr(Clock, "__init__", lambda self: setattr(self, "now", now))
    if v2_pair_reuse_temp or o32_current_history_temp or standing_first_allocation_temp:
        if not v2_predecessor_price_checked_on or not v2_predecessor_price_checked_at:
            raise AssertionError("native O30/O22 price dates must be hash-verified before stage preparation")
        settings["pricing"]["checked_on"] = v2_predecessor_price_checked_on
    else:
        settings["pricing"]["checked_on"] = now.date().isoformat()
    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            value = now if tz is not None else now.replace(tzinfo=None)
            return value.astimezone(tz) if tz is not None else value
    monkeypatch.setattr(campaign_inputs, "datetime", FrozenDateTime)
    lower = (now - timedelta(minutes=1)).isoformat()
    if o21_mode:
        window = {"not_before_utc": "2026-11-28T05:45:00+00:00",
            "not_after_utc": "2026-11-28T09:00:00+00:00"}
        dispatch_window = {"not_before_utc": "2026-11-28T05:45:00+00:00",
            "not_after_utc": "2026-11-28T07:45:00+00:00"}
    elif o22_mode:
        o22_payload = json.loads(Path(o22_timing_proposal_path).read_text(encoding="utf-8"))
        window = dict(o22_payload["execution_window_utc"])
        dispatch_window = dict(o22_payload["dispatch_window_utc"])
    else:
        window = {"not_before_utc": lower,
            "not_after_utc": (now + timedelta(hours=5)).isoformat()}
        dispatch_window = dict(window)
    decision = tmp_path / "SYNTHETIC-WAIVER-DECISION.md"
    decision.write_text(
        "## 2026-11-23 Waive deliberate pre-DAY fault, expiry and recovery experiments\n"
        "SYNTHETIC OFFLINE TEST ONLY; V-A/Z/G-FAIL remain WAIVED_NOT_TESTED.\n")
    settings["stage_inputs"]["acceptance"].update(
        workflow_profile=ACCEPTANCE_PROFILE,
        failure_workflow_profile=FAILURE_PROFILE,
        execution_window_utc=window,
        dispatch_window_utc=dispatch_window,
        azure_auxiliary_cleanup=True,
        failure_waiver={"confirmed": True, "source": str(decision),
            "sha256": hashlib.sha256(decision.read_bytes()).hexdigest()})
    settings["stage_inputs"]["acceptance"].pop("allowance", None)
    from cloud_network_benchmark.validation_profiles import CALIBRATION_PROFILE
    settings["stage_inputs"]["calibration"].update(workflow_profile=CALIBRATION_PROFILE,
        execution_window_utc=window, dispatch_window_utc=dict(window), azure_auxiliary_cleanup=False)
    settings["stage_inputs"]["calibration"].pop("allowance", None)
    settings["approvals"]["calibration_authorized"] = {"confirmed": True,
        "source": str(decision), "fields": {"execution_window_utc": window,
            "dispatch_window_utc": dict(window)}}
    paired_fields = settings["approvals"]["paired_acceptance"]["fields"]
    if standing_corrected_temp:
        # Match production's canonical UTC serialization of the sourced O33
        # windows exactly, including offsets/timestamp spelling.
        canonical_execution_window = campaign_inputs._profile_execution_window(
            settings["stage_inputs"]["acceptance"], "acceptance")
        canonical_dispatch_window = campaign_inputs._profile_dispatch_window(
            settings["stage_inputs"]["acceptance"], "acceptance",
            canonical_execution_window)
        paired_fields.update(
            execution_window_utc=canonical_execution_window,
            dispatch_window_utc=canonical_dispatch_window)
    else:
        paired_fields.update(execution_window_utc=window,
            dispatch_window_utc=dispatch_window)
    settings["pricing"]["workflow_profiles"] = [ACCEPTANCE_PROFILE, CALIBRATION_PROFILE]
    if native_history:
        if v2_pair_reuse_temp or o32_current_history_temp or standing_first_allocation_temp:
            from cloud_network_benchmark.v2_precreation_pair import PAIR
            s1 = retained["reservations"][PAIR[0]["reservation_id"]]
            s3 = retained["reservations"][PAIR[1]["reservation_id"]]
            if ({p: row["components"] for p, row in s1["plan"]["cost_envelopes"].items()}
                    != {p: row["components"] for p, row in s3["plan"]["cost_envelopes"].items()}
                    or s1["funding_moves"] != s3["funding_moves"]):
                raise AssertionError("closed v2 pair is not an identical sourced cost case")
            for provider, envelope in s1["plan"]["cost_envelopes"].items():
                settings["pricing"]["components"]["acceptance"][provider] = copy.deepcopy(
                    envelope["components"])
                settings["pricing"]["result_transfer"]["acceptance"][provider] = copy.deepcopy(
                    envelope["result_transfer"])
            aws_support = s1["plan"]["support"]["aws"]
            aws_input = Path(aws_support["expiry_input_path"])
            if (not aws_input.is_file() or hashlib.sha256(aws_input.read_bytes()).hexdigest()
                    != aws_support["expiry_input_sha256"]):
                raise AssertionError("original AWS expiry support input is unavailable or changed")
            aws_prices = json.loads(aws_input.read_text(encoding="utf-8"))
            settings["pricing"]["expiry"]["aws"]["automation_step_price"] = str(
                aws_prices["automation_step_price"])
            settings["pricing"]["expiry"]["aws"]["script_second_price"] = str(
                aws_prices["script_second_price"])
        # Reconcile to actual retained allocations plus actual free balances.
        # The v2 case reuses those allocations, so it adds no funding.
        settings["pricing"].pop("pending_eur_reserve_release", None)
        settings["pricing"]["funding"].update(
            {bucket: str(amount) for bucket, amount in native_funding_base.items()})
        settings["pricing"]["funding"].update(
            total_limit="300", working_limit="250", protected_buffer="50")
        candidate_cost_payload = campaign_inputs._cost_payload(settings, repository_root,
            stage="acceptance", draft=True)
        # Preserve the production plan's bucket accumulation order and default
        # Decimal context. A higher-precision independent sum can differ from
        # the actual per-plan funding by a final Decimal unit.
        candidate_additions = dict.fromkeys(native_funding_base, Decimal("0"))
        for config_id in ("exp-903-acceptance", "exp-003-acceptance"):
            parent_funding = {}
            for provider_row in candidate_cost_payload["provider_run_envelope_templates"][config_id].values():
                for component in provider_row["components"].values():
                    bucket = component["funding_bucket"]
                    if bucket not in candidate_additions:
                        raise AssertionError("candidate run envelope names an unconfigured funding bucket")
                    parent_funding[bucket] = parent_funding.get(bucket, Decimal("0")) + Decimal(
                        component["amount_usd"])
            # build_admission_request first reduces each parent's provider
            # envelopes into plan.funding, then this fixture sums those parent
            # mappings. Preserve that exact order for Decimal equivalence.
            for bucket, amount_value in parent_funding.items():
                candidate_additions[bucket] += amount_value
        if v2_pair_reuse_temp:
            expected_reuse = reusable_by_bucket
            # Match reconcile_cost_source's production-order accumulation and
            # subtraction exactly before passing the source through that API.
            production_mode_remaining = {bucket: native_funding_base[bucket]
                - expected_post_reuse_consumed[bucket] for bucket in funding_buckets}
            if production_mode_remaining != expected_post_reuse_free:
                raise AssertionError("precise post-restoration funding source does not reconcile to exact free balances")
            if candidate_additions != expected_reuse:
                raise AssertionError(f"generated pair cost differs from exact restored funding: {candidate_additions}")
            native_funding_totals = dict(native_funding_base)
        elif o32_current_history_temp:
            # The 1007-history ledger still has free funds. O32 authorizes only
            # the positive shortfall after those balances are applied, not the
            # full next-pair envelope a second time.
            current_free = {bucket: Decimal(retained.get("funding_remaining", {}).get(
                bucket, "0")) for bucket in native_funding_base}
            o32_funding_increment = {bucket: max(candidate_additions[bucket]
                - current_free[bucket], Decimal("0")) for bucket in native_funding_base}
            financial_controls.validate_o32_incremental_funding(o32_funding_increment)
            native_funding_totals = {bucket: native_funding_base[bucket]
                + o32_funding_increment[bucket] for bucket in native_funding_base}
        elif standing_first_allocation_temp:
            # Preserve the exact component shortfall. On corrected history,
            # derive source totals from actual still-consumed commitments plus
            # the requested pair target, allowing the returned primary surplus
            # to be withdrawn through the same reconciliation transaction.
            if standing_corrected_temp:
                consumed = dict.fromkeys(native_funding_base, Decimal("0"))
                for record in retained.get("reservations", {}).values():
                    for bucket, amount_value in record.get("funding_moves", {}).items():
                        released = Decimal(str(record.get("released_by_bucket", {}).get(bucket, "0")))
                        consumed[bucket] = consumed.get(bucket, Decimal("0")) + max(
                            Decimal(str(amount_value)) - released, Decimal("0"))
                standing_production_consumed = consumed
                # Only source-total addition receives extra precision; the
                # consumed subtotal above matches reconcile_cost_source's
                # normal-context accumulation exactly.
                with localcontext() as decimal_context:
                    decimal_context.prec = 80
                    native_funding_totals = {bucket: consumed[bucket] + candidate_additions[bucket]
                        for bucket in native_funding_base}
            else:
                current_free = {bucket: Decimal(str(retained.get(
                    "funding_remaining", {}).get(bucket, "0")))
                    for bucket in native_funding_base}
                standing_funding_increment = {bucket: max(
                    candidate_additions[bucket] - current_free[bucket], Decimal("0"))
                    for bucket in native_funding_base}
                native_funding_totals = {bucket: native_funding_base[bucket]
                    + standing_funding_increment[bucket] for bucket in native_funding_base}
        else:
            native_funding_totals = {bucket: native_funding_base[bucket] + candidate_additions[bucket]
                for bucket in native_funding_base}
        settings["pricing"]["funding"].update(
            {bucket: str(amount) for bucket, amount in native_funding_totals.items()})
    else:
        reserve_request = {"status": "pending", "currency": "EUR",
            "prior_release_eur": "37", "additional_release_eur": "13",
            "cumulative_release_eur": "50"}
        settings["pricing"]["pending_eur_reserve_release"] = reserve_request
        settings["pricing"]["funding"].update(primary="230", replacements="0", tax="20",
            uncertainty="25", total_limit="300", working_limit="250", protected_buffer="50")
    standing_source_ref = None
    if standing_first_allocation_temp:
        # This authority is deliberately synthetic and exists only in this
        # disposable test process. It exercises the production Source parser,
        # typed card, canonical plan validators and locked ledger writer; it is
        # not a substitute for a genuine human decision or production pin.
        standing_payload = {
            "schema_version": 1,
            "kind": "genuine-human-standing-S1-S3-working-allocation",
            "whole_thesis_and_cumulative_cash_ceiling_eur": "1000",
            "pair_working_funding_max_usd": {"primary": "11.6284",
                "uncertainty": "3.4885", "tax": "0", "replacements": "0",
                "optional": "0", "total": "15.1169"},
            "parent_cap_eur": "8", "stage_cap_eur": "16",
            "new_reserve_release_eur": "0",
            "predecessor_terminal_and_cleanup_closed_required": True,
            "stop_after_first_verified_pair": True,
            "normal_all_cloud_S1_S3_only": True,
            "DAY_or_WEEK_or_pilot_authority": False,
            "dispatch_by_this_record": False,
            "ledger_or_funding_mutation_by_this_record": False,
            "current_closed_ledger": {"revision": 1016,
                "sha256": "278832a76f5dc2a688b5cbc889c88d4d01b4f256657e56aa841abe4b60200849"},
            "source_message": {"role": "user", "raw_line_sha256": "a" * 64},
            "test_fixture_only": True,
        }
        if standing_corrected_temp:
            standing_source_path = Path(standing_external_source_path)
            standing_source_sha256 = standing_external_source_sha256
            standing_payload = standing_external_payload
        else:
            standing_source_path = tmp_path / "SYNTHETIC-TEMP-STANDING-ALLOCATION.json"
            standing_source_path.write_text(json.dumps(standing_payload, sort_keys=True) + "\n",
                encoding="utf-8")
            standing_source_sha256 = hashlib.sha256(standing_source_path.read_bytes()).hexdigest()
        standing_source_ref = {"path": str(standing_source_path),
            "sha256": standing_source_sha256}
        settings["pricing"]["continuation_working_allocation_amendment"] = standing_source_ref
        if (standing_corrected_temp and standing_payload.get("kind") in (
                "genuine-human-standing-S1-S3-successor-working-allocation",
                "genuine-human-standing-S1-S3-next-successor-working-allocation")):
            standing_source_model = financial_controls.Source.model_validate(standing_source_ref)
            current_baseline = standing_payload.get("current_closed_ledger")
            if (not isinstance(current_baseline, dict)
                    or current_baseline.get("revision") != retained.get("revision")
                    or current_baseline.get("sha256") != native_history_sha256):
                raise AssertionError("standing Source differs from the exact supplied closed ledger")
            total_ceiling_source = financial_controls.Source.model_validate(
                settings["pricing"]["continuation_total_ceiling_amendment"])
            prior_budget_source = financial_controls.Source.model_validate(
                settings["pricing"]["continuation_budget_amendment"])
            prior_ceiling_source = financial_controls.Source.model_validate(
                settings["pricing"]["continuation_ceiling_amendment"])
            validated_source = financial_controls.validate_continuation_working_allocation_source(
                standing_source_model, total_ceiling_amendment=total_ceiling_source,
                prior_budget_amendment=prior_budget_source,
                prior_ceiling_amendment=prior_ceiling_source)
            assert validated_source == standing_source_model
        else:
            monkeypatch.setattr(financial_controls,
                "_CONTINUATION_WORKING_ALLOCATION_SHA256", standing_source_sha256)
    declared_funding = sum(Decimal(settings["pricing"]["funding"][key])
        for key in ("primary", "replacements", "tax", "uncertainty"))
    assert (declared_funding == sum(native_funding_totals.values(), Decimal("0"))
            and declared_funding > Decimal("250") if native_history
            else Decimal("250") < declared_funding <= Decimal("300"))

    stage = prepare_stage({"stage": "acceptance"}, settings, repository_root,
        Path(settings["state_root"]), Path(settings["results_root"]), Clock(), draft=True)
    if native_history:
        # Create the lock marker through the production initializer, restore the
        # exact closed native history into this TEMP ledger, then switch only its
        # active cost source through the production reconciliation boundary.
        # The review artifact is visibly synthetic and exists only to qualify
        # the offline operator fixture; it is not an O3 price review or authority.
        from cloud_network_benchmark.admission import BudgetLedger, load_cost_inputs
        candidate_costs = load_cost_inputs(Path(stage["cost_input_path"]))
        temp_ledger = BudgetLedger(Path(stage["ledger_path"]), scope_id=stage["scope_id"],
            utc_now=lambda: now, monotonic_now=time.monotonic,
            controller_session_id=stage["controller_session_id"])
        temp_ledger.initialize(candidate_costs)
        copied_ledger_path = Path(stage["ledger_path"])
        original_free = copy.deepcopy(retained["funding_remaining"])
        install_fd = temp_ledger._lock()
        try:
            install_path = copied_ledger_path.with_name(copied_ledger_path.name + ".exact-install")
            with install_path.open("wb") as stream:
                stream.write(native_history_bytes)
                stream.flush()
                os.fsync(stream.fileno())
            install_path.chmod(0o600)
            os.replace(install_path, copied_ledger_path)
            copied_ledger_path.chmod(0o600)
        finally:
            from cloud_network_benchmark.admission import _release_ledger_lock
            _release_ledger_lock(install_fd)
        if v2_pair_reuse_temp:
            from cloud_network_benchmark import v2_precreation_pair
            test_decision_pin = hashlib.sha256(
                b"cnb-test-only-v2-precreation-pair-reuse-decision-v1").hexdigest()
            monkeypatch.setattr(v2_precreation_pair, "_DECISION_SHA256", test_decision_pin)
            pre_reuse_sha256 = hashlib.sha256(native_history_bytes).hexdigest()
            reuse_result = v2_precreation_pair.apply_v2_precreation_pair_reuse(
                copied_ledger_path, expected_ledger_sha256=pre_reuse_sha256,
                stage_log_sha256={member["scenario"]: member["stage_log_sha256"]
                                  for member in v2_precreation_pair.PAIR},
                decision_sha256=test_decision_pin)
            if reuse_result.get("status") != "pair_cancelled_unused":
                raise AssertionError("TEMP v2 pair restoration did not complete")
            restored_state = temp_ledger._read()
            expected_restored_free = {bucket: str(expected_post_reuse_free[bucket])
                for bucket in funding_buckets}
            restored_consumed = dict.fromkeys(funding_buckets, Decimal("0"))
            for record in restored_state["reservations"].values():
                for bucket, amount in record.get("funding_moves", {}).items():
                    released = Decimal(record.get("released_by_bucket", {}).get(bucket, "0"))
                    restored_consumed[bucket] = restored_consumed.get(bucket, Decimal("0")) + max(
                        Decimal(amount) - released, Decimal("0"))
            if restored_state["funding_remaining"] != expected_restored_free:
                raise AssertionError("v2 TEMP restore differs from exact original pair allocations")
            if restored_consumed != expected_post_reuse_consumed:
                raise AssertionError("v2 TEMP consumed commitments differ from post-restoration source derivation")
        reconciliation_source = tmp_path / "SYNTHETIC-OFFLINE-COST-SOURCE-RECONCILIATION.txt"
        reconciliation_source.write_text(
            "SYNTHETIC OFFLINE TEST ONLY; not a price review or launch authority.\n",
            encoding="utf-8")
        review_evidence = {"evidence_id": "SYNTHETIC-OFFLINE-COST-SOURCE-RECONCILIATION",
            "source_path": str(reconciliation_source),
            "source_sha256": hashlib.sha256(reconciliation_source.read_bytes()).hexdigest(),
            "reviewed_payload_sha256": candidate_costs.payload_sha256,
            "scope_id": stage["scope_id"], "status": "reviewed"}
        if v2_pair_reuse_temp:
            temp_ledger.reconcile_cost_source(candidate_costs, review_evidence)
            reconciled_state = temp_ledger._read()
            if reconciled_state["funding_remaining"] != expected_restored_free:
                raise AssertionError("cost-source reconciliation added or removed funding after v2 restoration")
        elif o32_current_history_temp:
            o32_amendment_bundle = {
                "total_ceiling_amendment": {"path": str(o32_source_path),
                    "sha256": financial_controls._O32_TOTAL_CEILING_AMENDMENT_SHA256},
                "prior_budget_amendment": settings["pricing"]["continuation_budget_amendment"],
                "prior_ceiling_amendment": settings["pricing"]["continuation_ceiling_amendment"],
            }
            temp_ledger.reconcile_cost_source(candidate_costs, review_evidence,
                o32_financial_amendment=o32_amendment_bundle)
            reconciled_state = temp_ledger._read()
            expected_incremented_free = {bucket: Decimal(str(original_free.get(bucket, "0")))
                + o32_funding_increment[bucket] for bucket in native_funding_base}
            actual_incremented_free = {bucket: Decimal(str(reconciled_state["funding_remaining"].get(
                bucket, "0"))) for bucket in native_funding_base}
            if actual_incremented_free != expected_incremented_free:
                raise AssertionError("O32 cost reconciliation did not add only the candidate pair funding")
            for state_key in ("reservations", "events", "claims", "campaign_claims"):
                original_rows = retained.get(state_key, {})
                current_rows = reconciled_state.get(state_key, {})
                if any(current_rows.get(key) != value for key, value in original_rows.items()):
                    raise AssertionError(f"O32 cost reconciliation changed retained {state_key}")
            for history_key in ("history", "source_history"):
                if history_key in retained:
                    prefix = retained[history_key]
                    if reconciled_state.get(history_key, [])[:len(prefix)] != prefix:
                        raise AssertionError(f"O32 cost reconciliation changed retained {history_key} prefix")
        elif standing_first_allocation_temp:
            # The standing Source transaction is intentionally deferred until
            # the actual generated pair plans and typed card are available.
            standing_candidate_costs = candidate_costs
            standing_review_evidence = review_evidence
            standing_snapshot_source_bytes = native_history_bytes
        else:
            temp_ledger.reconcile_cost_source(candidate_costs, review_evidence)
    stage_results = Path(stage["results_root"])
    if stage_results.parent != isolated_results or stage_results.exists() is False:
        raise AssertionError("generated acceptance results must occupy one unique results/<stage-id> directory")
    def preserve_failed_stage_results(reason: str) -> None:
        """Copy actual failed-run artifacts before the pytest finalizer removes them."""
        if not stage_results.is_dir() or stage_results.is_symlink():
            return
        evidence = tmp_path / "actual-failed-operator-stage-results"
        if evidence.exists():
            raise AssertionError(f"failure evidence destination already exists: {evidence}")
        shutil.copytree(stage_results, evidence)
        hashes = {}
        for artifact in sorted(evidence.rglob("*")):
            if artifact.is_file() and not artifact.is_symlink():
                hashes[artifact.relative_to(evidence).as_posix()] = hashlib.sha256(artifact.read_bytes()).hexdigest()
        print("ACTUAL_OPERATOR_FAILURE_RESULTS=" + json.dumps({"reason": reason,
            "source": str(stage_results), "preserved": str(evidence),
            "sha256_by_file": hashes}, sort_keys=True))
    request.addfinalizer(lambda: shutil.rmtree(stage_results, ignore_errors=True))
    generated = Path(stage["entries"][0]["config_path"]).parent
    request.addfinalizer(lambda: shutil.rmtree(generated, ignore_errors=True))
    assert stage["status"] == "DRAFT_UNAPPROVED"
    assert [entry["entry_id"] for entry in stage["entries"]] == ["V-S1", "V-S3"]
    assert stage["failure_waiver"]["not_tested"] == ["V-A-FAIL", "V-Z-FAIL", "V-G-FAIL"]

    # Resolve the actual six parent/provider bindings through the same runtime,
    # manifest, config and cost loaders used by financial preflight.
    bindings = []
    lifecycle_clock_base = now
    for entry in stage["entries"]:
        assert set(entry["run_ids"]) == {"aws", "azure", "gcp"}
        assert len(set(entry["run_ids"].values())) == 3
        runtime = load_runtime_config(Path(entry["runtime_config_path"]),
            selected_providers=set(entry["run_ids"]), allow_missing_approval_evidence=True)
        parent, children = load_initialized_campaign(Path(entry["parent_manifest_path"]),
            repository_root=repository_root, config_path=Path(entry["config_path"]))
        lifecycle_clock_base = max(lifecycle_clock_base, parent.updated_at,
            *(child.updated_at for child in children.values()))
        campaign, _ = resolve_campaign(Path(entry["config_path"]), repository_root)
        costs = load_cost_inputs(Path(entry["cost_inputs_path"]))
        admission, plan = build_admission_request(campaign=campaign, parent=parent,
            children=children, costs=costs, runtime=runtime,
            controller_session_id=stage["controller_session_id"])
        bindings.append((entry, financial_binding(plan, admission)))
        assert set(children) == {"aws", "azure", "gcp"}
        assert Path(entry["private_root"]).is_dir()

    assert len({row["campaign_id"] for _, row in bindings}) == 2
    assert sum(len(row["run_ids"]) for _, row in bindings) == 6
    assert len({str(Path(entry["private_root"])) for entry, _ in bindings}) == 2

    # Bind a typed, explicitly non-authorizing FinancialAuthorization fixture
    # to those real identities. Its checked price/FX/liability inputs are local
    # synthetic files; they do not represent a current quote or ledger state.
    auth_root = tmp_path / "synthetic-authority"
    auth_root.mkdir()
    _ledger, _plans, card, card_path = synthetic_finances(auth_root, count=2, paid=True)
    if o22_mode:
        valid_until = datetime.fromisoformat(json.loads(
            Path(o22_timing_proposal_path).read_text(encoding="utf-8"))[
                "execution_window_utc"]["not_after_utc"].replace("Z", "+00:00"))
    else:
        valid_until = (datetime(2026, 11, 28, 9, 0, tzinfo=timezone.utc)
            if o21_mode else datetime(2026, 11, 28, 7, 0, tzinfo=timezone.utc)
            if o9_native_history else datetime(2026, 11, 27, 7, 0, tzinfo=timezone.utc))
    card.update(batch_id="fixed-pre-day-v1", stage_id=stage["stage_id"],
        ledger_scope_id=stage["scope_id"], approved_by="SYNTHETIC-OFFLINE-TEST",
        approved_at=now.isoformat(), valid_from=(now - timedelta(minutes=1)).isoformat(),
        valid_until=valid_until.isoformat(), approved_run_count=6,
        entries=[value for _entry, value in bindings])
    if v2_pair_reuse_temp or o32_current_history_temp or standing_first_allocation_temp:
        # Bind the TEMP-only typed card to the exact predecessor financial
        # assumptions. This avoids inheriting synthetic FX/fee values while
        # retaining the real per-provider price inputs from the sourced pair.
        protected_root = Path(
            "/u/halle/brek/home_at/cnb/private/pre-day-release-20261122/"
            "fixed-batch-KoPvIO/protected-compact")
        predecessor_card_path = protected_root / "overnight-acceptance-O30-20261128" / "financial-authorization-O30-01.json"
        predecessor_card_sha256 = "03459f155b938465d034f09e14a638f8af42b85ece14e08b6a919ecf78b62b6f"
        fx_source = {
            "path": str(protected_root / "overnight-acceptance-O22-20261128" / "fx-review-O22-01.json"),
            "sha256": "9944a3c567834dc6464fe3e3002bce0ae208cea3f04821af5d65f979ab6d94a1"}
        external_source = {
            "path": str(protected_root / "overnight-acceptance-O22-20261128" / "external-liability-review-O22-01.json"),
            "sha256": "7df973b777eb614188b4cbe30b45fd3101b3898dbca1ff20afb624b784bf5dbf"}
        if standing_corrected_temp:
            fx_source = {"path": standing_fx_path, "sha256": standing_fx_sha256}
            external_source = {"path": standing_external_liability_path,
                "sha256": standing_external_liability_sha256}
        if predecessor_card_path.is_symlink() or not predecessor_card_path.is_file():
            raise AssertionError("native v2 TEMP proof O30 card is unavailable or unsafe")
        predecessor_bytes = predecessor_card_path.read_bytes()
        if hashlib.sha256(predecessor_bytes).hexdigest() != predecessor_card_sha256:
            raise AssertionError("native v2 TEMP proof O30 card differs from its retained source pin")
        predecessor_card = json.loads(predecessor_bytes)
        retained_source_payloads = {}
        for source_name, expected_source in (("fx", fx_source),
                ("external_liabilities", external_source)):
            source_ref = predecessor_card.get(source_name, {})
            if (not standing_corrected_temp and (
                    source_ref.get("path") != expected_source["path"]
                    or source_ref.get("sha256") != expected_source["sha256"])):
                raise AssertionError(f"retained O30 {source_name} source differs from its reviewed pin")
            source_path = Path(expected_source["path"])
            if (not source_path.is_absolute() or source_path.is_symlink()
                    or not source_path.is_file()):
                raise AssertionError(f"retained O30 {source_name} source is unavailable or unsafe")
            source_bytes = source_path.read_bytes()
            if hashlib.sha256(source_bytes).hexdigest() != expected_source["sha256"]:
                raise AssertionError(f"retained O30 {source_name} source is unavailable or changed")
            retained_source_payloads[source_name] = json.loads(source_bytes)
            typed_model = (financial_controls.FxQuote if source_name == "fx"
                else financial_controls.CheckedSource)
            typed_fields = set(typed_model.model_fields)
            card[source_name] = {key: value for key, value in {
                **expected_source, **retained_source_payloads[source_name]}.items()
                if key in typed_fields}
        if (not retained_source_payloads["fx"].get("conservative_eur_per_unit")
                or retained_source_payloads["fx"].get("currency") != "USD"
                or retained_source_payloads["fx"].get("budget_currency") != "EUR"):
            raise AssertionError("current FX Source must provide a conservative USD-to-EUR rate")
        external_payload = retained_source_payloads["external_liabilities"]
        if (external_payload.get("gross_eur") != "5.00"
                or external_payload.get("personal_cash_eur") != "5.00"
                or external_payload.get("ledger_scope_id") != stage["scope_id"]):
            raise AssertionError("retained O30 external-liability source differs from the €5.00 high-water")
        for field in ("fx_card_fee_rate", "fixed_fees_eur"):
            if field not in predecessor_card:
                raise AssertionError(f"retained O30 card has no {field}")
            card[field] = predecessor_card[field]
        if Decimal(str(card["fx_card_fee_rate"])) != 0 or Decimal(str(card["fixed_fees_eur"])) != 0:
            raise AssertionError("retained O30 card fee assumptions differ from its verified zero-fee inputs")
        effective_rate = (Decimal(retained_source_payloads["fx"]["conservative_eur_per_unit"])
            * (Decimal("1") + Decimal(str(card["fx_card_fee_rate"]))))
        historical_max_rate = max((Decimal(str((record.get("financial") or {}).get("rate", "0")))
            for record in retained["reservations"].values()), default=Decimal("0"))
        if effective_rate != historical_max_rate:
            raise AssertionError("TEMP successor effective FX differs from the retained historical maximum")
        historical_external = max((Decimal(str((record.get("financial") or {}).get(
            "external_gross_eur", "0"))) for record in retained["reservations"].values()),
            default=Decimal("0"))
        if (Decimal(str(predecessor_card.get("other_gross_eur", "-1"))) != historical_external
                or Decimal(str(predecessor_card.get("other_personal_cash_eur", "-1"))) != historical_external
                or Decimal(str(predecessor_card.get("other_gross_eur", "0"))) != Decimal("5.00")):
            raise AssertionError("retained O30 external-liability source does not preserve the €5.00 high-water")
        card["other_gross_eur"] = str(historical_external)
        card["other_personal_cash_eur"] = str(historical_external)
    continuation_ceiling = (str(json.loads(o32_source_path.read_text(encoding="utf-8"))[
            "whole_thesis_ceiling_eur"]) if (o32_current_history_temp or standing_first_allocation_temp) else
        "700" if o16_native_history else "500" if o9_native_history else "400")
    provider_ceiling = (str(json.loads(Path(o16_ceiling_amendment_path).read_text(
        encoding="utf-8"))["effective_limits"]["whole_thesis_eur"])
        if o32_current_history_temp or standing_first_allocation_temp else continuation_ceiling)
    card["caps"].update(project_eur=continuation_ceiling,
        working_eur=continuation_ceiling if native_history else "302", protected_eur="0",
        personal_cash_eur=continuation_ceiling, run_eur="8",
        batch_eur=continuation_ceiling if native_history else "233", stage_eur="16",
        providers_eur={provider: provider_ceiling if native_history else "16"
            for provider in ("aws", "azure", "gcp")})
    cost_file = Path(stage["cost_input_path"])
    from cloud_network_benchmark.admission import load_cost_inputs
    costs_hash = load_cost_inputs(cost_file).payload_sha256
    card["price"].update(path=str(cost_file), sha256=costs_hash,
        checked_at=(v2_predecessor_price_checked_at if (v2_pair_reuse_temp or o32_current_history_temp or standing_first_allocation_temp)
            else now.isoformat()), valid_until=valid_until.isoformat())
    for key in ("fx", "external_liabilities"):
        reference = card[key]
        if v2_pair_reuse_temp or o32_current_history_temp or standing_first_allocation_temp:
            # Genuine reviewed predecessor sources are immutable. Their
            # checked/validity windows are already required to cover this TEMP
            # qualification; never rewrite a protected source file.
            continue
        source_path = Path(reference["path"])
        source = json.loads(source_path.read_text())
        source.update(checked_at=now.isoformat(), valid_until=valid_until.isoformat())
        if key == "external_liabilities":
            source.update(ledger_scope_id=stage["scope_id"], currency="EUR",
                gross_eur="0", personal_cash_eur="0", excludes_this_ledger=True)
        source_path.write_text(json.dumps(source, sort_keys=True) + "\n")
        reference.update(sha256=hashlib.sha256(source_path.read_bytes()).hexdigest(),
            checked_at=now.isoformat(), valid_until=valid_until.isoformat())
    private_policy_path = os.environ.get("CNB_O2_PRIVATE_POLICY_PATH")
    if native_history and not private_policy_path:
        raise AssertionError("native O3 history qualification requires the genuine O2 EUR400 policy source")
    if native_history and not continuation_source_path:
        raise AssertionError("native O3 history qualification requires the genuine continuation source")
    if private_policy_path:
        private_policy = Path(private_policy_path)
        if (not private_policy.is_absolute() or private_policy.is_symlink()
                or not private_policy.is_file()):
            raise AssertionError("configured O2 policy source must be an existing absolute non-symlink file")
        amendment_ref = {"path": str(private_policy),
            "sha256": hashlib.sha256(private_policy.read_bytes()).hexdigest()}
        if amendment_ref["sha256"] != financial_controls._O2_AMENDMENT_SHA256:
            raise AssertionError("configured O2 policy source does not match the production pin")
    else:
        amendment_ref = synthetic_o2_amendment(auth_root / "SYNTHETIC-O2-policy.json")
        # Public offline fixture mode remains explicitly synthetic; private
        # native qualification sets CNB_O2_PRIVATE_POLICY_PATH and keeps the
        # production SHA pin unchanged.
        monkeypatch.setattr(financial_controls, "_O2_AMENDMENT_SHA256", amendment_ref["sha256"])
    card["financial_policy_amendment"] = amendment_ref
    if native_history:
        continuation_path = Path(continuation_source_path)
        continuation_sha256 = "3d30cf5eeb0b59714ffca6fd91cb315e87e9ae68caa232a11282e71d3d9ed49e"
        if (not continuation_path.is_absolute() or continuation_path.is_symlink()
                or not continuation_path.is_file()
                or hashlib.sha256(continuation_path.read_bytes()).hexdigest() != continuation_sha256):
            raise AssertionError("native O3 continuation source differs from its reviewed byte pin")
        card["continuation_authorization"] = {"path": str(continuation_path),
            "sha256": continuation_sha256}
        if retry_cap_removal_path:
            card["continuation_exposure_amendment"] = {
                "path": str(retry_cap_path), "sha256": retry_cap_sha256}
        if o9_native_history:
            card["continuation_resume_source"] = settings["pricing"]["continuation_resume_source"]
            card["continuation_budget_amendment"] = settings["pricing"]["continuation_budget_amendment"]
            card["continuation_timing_proposal"] = settings["pricing"]["continuation_timing_proposal"]
        if o21_mode or o22_mode:
            card["continuation_timing_proposal"] = settings["pricing"]["continuation_timing_proposal"]
        if o16_native_history:
            ceiling_path = Path(o16_ceiling_amendment_path)
            ceiling_sha256 = "7c2e23e5542316ab6e53e000595542af9912d3887d6ac340e11321e2a6c781c5"
            if (not ceiling_path.is_absolute() or ceiling_path.is_symlink()
                    or not ceiling_path.is_file()
                    or hashlib.sha256(ceiling_path.read_bytes()).hexdigest() != ceiling_sha256):
                raise AssertionError("native O16 ceiling source differs from its reviewed byte pin")
            card["continuation_ceiling_amendment"] = {"path": str(ceiling_path),
                "sha256": ceiling_sha256}
        if o32_current_history_temp or standing_first_allocation_temp:
            card["continuation_total_ceiling_amendment"] = {
                "path": str(o32_source_path),
                "sha256": financial_controls._O32_TOTAL_CEILING_AMENDMENT_SHA256}
        if standing_first_allocation_temp:
            card["continuation_working_allocation_amendment"] = standing_source_ref
    # Exercise the production financial validator one unit above the exact
    # source-bound ceiling while keeping all predecessor history and inputs.
    over_working = copy.deepcopy(card)
    over_working["caps"]["working_eur"] = (str(Decimal(continuation_ceiling) + Decimal("1"))
        if o32_current_history_temp or standing_first_allocation_temp else
        "701" if o16_native_history else
        "501" if o9_native_history else "401") if native_history else "303"
    over_working_path = auth_root / "SYNTHETIC-O2-over-working-cap.json"
    over_working_path.write_text(json.dumps(over_working, sort_keys=True) + "\n")
    over_working_ref = {"source_path": str(over_working_path),
        "source_sha256": hashlib.sha256(over_working_path.read_bytes()).hexdigest()}
    try:
        financial_controls.validate_authority(over_working_ref, binding=bindings[0][1],
            scope_id=stage["scope_id"], now=now, end=now + timedelta(seconds=4200))
    except financial_controls.FinancialError as exc:
        assert exc.reason == "financial_ceiling_exceeded"
    else:
        raise AssertionError("source policy must reject working headroom above its authorized whole-project ceiling")
    if o32_current_history_temp:
        def reject_o32_card(candidate, *, expected_reason, label, binding=None):
            candidate_path = auth_root / f"SYNTHETIC-O32-{label}.json"
            candidate_path.write_text(json.dumps(candidate, sort_keys=True) + "\n")
            candidate_ref = {"source_path": str(candidate_path),
                "source_sha256": hashlib.sha256(candidate_path.read_bytes()).hexdigest()}
            try:
                financial_controls.validate_authority(candidate_ref,
                    binding=bindings[0][1] if binding is None else binding,
                    scope_id=stage["scope_id"], now=now,
                    end=now + timedelta(seconds=4200))
            except financial_controls.FinancialError as exc:
                if exc.reason != expected_reason:
                    raise AssertionError(f"O32 {label} rejected for {exc.reason}, expected {expected_reason}") from exc
            else:
                raise AssertionError(f"O32 {label} unexpectedly passed production financial validation")

        for cap_name, cap_value in (("stage_eur", "17"), ("run_eur", "9")):
            over_cap = copy.deepcopy(card)
            over_cap["caps"][cap_name] = cap_value
            reject_o32_card(over_cap, expected_reason="financial_ceiling_exceeded",
                label=f"over-{cap_name}")

        wrong_source = copy.deepcopy(card)
        wrong_source["continuation_total_ceiling_amendment"] = copy.deepcopy(
            card["continuation_ceiling_amendment"])
        reject_o32_card(wrong_source, expected_reason="financial_amendment_invalid",
            label="wrong-total-ceiling-source")

        new_reserve_payload = json.loads(o32_source_path.read_text(encoding="utf-8"))
        new_reserve_payload["new_reserve_release_eur"] = "0.01"
        new_reserve_path = auth_root / "SYNTHETIC-O32-new-reserve-source.json"
        new_reserve_path.write_text(json.dumps(new_reserve_payload, sort_keys=True) + "\n")
        new_reserve_card = copy.deepcopy(card)
        new_reserve_card["continuation_total_ceiling_amendment"] = {
            "path": str(new_reserve_path),
            "sha256": hashlib.sha256(new_reserve_path.read_bytes()).hexdigest()}
        reject_o32_card(new_reserve_card, expected_reason="financial_amendment_invalid",
            label="new-reserve")

        missing_parent = copy.deepcopy(card)
        missing_parent["entries"] = missing_parent["entries"][:1]
        missing_parent["approved_run_count"] = 3
        reject_o32_card(missing_parent, expected_reason="financial_scope_mismatch",
            label="missing-second-parent", binding=bindings[0][1])
    card_path.write_text(json.dumps(card, sort_keys=True) + "\n")
    settings["approvals"]["paid_authorization"] = {"confirmed": True,
        "source": str(card_path), "sha256": hashlib.sha256(card_path.read_bytes()).hexdigest()}

    if standing_first_allocation_temp:
        # Funding-only qualification stops here, before Terraform mirror
        # lookup or provider lifecycle code. Plans are still generated from
        # the real prepared DRAFT entries and use the real typed TEMP card.
        from cloud_network_benchmark.admission import BudgetLedger
        from cloud_network_benchmark.lifecycle_runtime import build_admission_request
        card_ref = {"evidence_id": "SYNTHETIC-TEMP-ONLY-STANDING-CARD",
            "source_path": str(card_path),
            "source_sha256": hashlib.sha256(card_path.read_bytes()).hexdigest()}
        financial_plans = []
        pair_funding = dict.fromkeys((*native_funding_base, "optional"), Decimal("0"))
        for entry in stage["entries"]:
            runtime = load_runtime_config(Path(entry["runtime_config_path"]),
                selected_providers=set(entry["run_ids"]), allow_missing_approval_evidence=True)
            runtime["approval_evidence"] = {key: card_ref for key in
                ("paid_authorization", "f10_offline", "quota_review")}
            parent, children = load_initialized_campaign(Path(entry["parent_manifest_path"]),
                repository_root=repository_root, config_path=Path(entry["config_path"]))
            campaign, _ = resolve_campaign(Path(entry["config_path"]), repository_root)
            entry_costs = load_cost_inputs(Path(entry["cost_inputs_path"]))
            request_value, plan_value = build_admission_request(campaign=campaign,
                parent=parent, children=children, costs=entry_costs, runtime=runtime,
                ledger_state=temp_ledger._read(),
                controller_session_id=stage["controller_session_id"])
            if plan_value.costs.payload_sha256 != standing_candidate_costs.payload_sha256:
                raise AssertionError("standing pair DRAFT does not use the reviewed candidate cost payload")
            for bucket, value in plan_value.funding.items():
                pair_funding[bucket] = pair_funding.get(bucket, Decimal("0")) + Decimal(str(value))
            financial_plans.append((plan_value, request_value))
        if len(financial_plans) != 2 or sum(
                len(plan.child_identities) for plan, _request_value in financial_plans) != 6:
            raise AssertionError("standing funding TEMP proof needs two real parent plans and six children")
        if ({bucket: pair_funding[bucket] for bucket in candidate_additions}
                != candidate_additions or pair_funding["optional"] != 0):
            raise AssertionError("generated pair component funding differs from the exact candidate shortfall")
        if standing_corrected_temp:
            with localcontext() as decimal_context:
                decimal_context.prec = 80
                source_target_increment = {bucket: native_funding_totals[bucket]
                    - standing_production_consumed[bucket] for bucket in native_funding_base}
            if ({bucket: source_target_increment.get(bucket, Decimal("0"))
                    for bucket in pair_funding}
                    != pair_funding):
                raise AssertionError("corrected source target minus production-order consumed funding differs from actual pair funding")
            if any(source_target_increment.get(bucket, Decimal("0")) != 0
                    for bucket in ("tax", "optional")):
                raise AssertionError("corrected standing target introduced tax or optional funding")
        if standing_snapshot_source_bytes != native_history_bytes:
            raise AssertionError("standing TEMP baseline is not the exact closed1016 byte source")
        original_snapshot_path = Path(native_history_source)
        if original_snapshot_path.read_bytes() != standing_snapshot_source_bytes:
            raise AssertionError("original closed1016 snapshot changed during TEMP qualification")
        before_state = temp_ledger._read()
        before_revision = before_state["revision"]
        funding_buckets = ("primary", "replacements", "tax", "uncertainty", "optional")
        before_free = {bucket: Decimal(str(before_state["funding_remaining"].get(bucket, "0")))
            for bucket in funding_buckets}
        expected_increment = {bucket: max(pair_funding[bucket] - before_free[bucket], Decimal("0"))
            for bucket in funding_buckets}
        expected_target_delta = {bucket: pair_funding[bucket] - before_free[bucket]
            for bucket in funding_buckets}
        successor_allocation_source = (standing_payload.get("kind") ==
            "genuine-human-standing-S1-S3-successor-working-allocation")
        if ((standing_corrected_temp and not successor_allocation_source and
                (expected_increment.get("primary", Decimal("0")) != 0
                 or expected_target_delta.get("primary", Decimal("0")) >= 0
                 or expected_increment.get("uncertainty", Decimal("0")) <= 0))
                or (not standing_corrected_temp and
                    (expected_increment.get("primary", Decimal("0")) <= 0
                     or expected_increment.get("uncertainty", Decimal("0")) <= 0))
                or any(expected_increment.get(bucket, Decimal("0")) != 0
                    for bucket in ("tax", "replacements"))):
            raise AssertionError("standing TEMP proof must use exact per-bucket shortfall and surplus withdrawal")
        if sum(expected_increment.values(), Decimal("0")) <= 0:
            raise AssertionError("standing TEMP proof did not derive a positive actual shortfall")
        if (not standing_candidate_costs or not standing_review_evidence
                or standing_source_ref is None):
            raise AssertionError("standing TEMP funding inputs were not prepared before DRAFT")
        first_result = temp_ledger.reconcile_cost_source(
            standing_candidate_costs, standing_review_evidence,
            continuation_working_allocation_amendment=standing_source_ref,
            financial_plans=financial_plans)
        after_state = temp_ledger._read()
        actual_after = {bucket: Decimal(str(after_state["funding_remaining"].get(bucket, "0")))
            for bucket in funding_buckets}
        if (first_result.get("revision") != before_revision + 1
                or after_state["revision"] != before_revision + 1):
            raise AssertionError("standing reconciliation must append exactly one TEMP ledger revision")
        actual_delta = {bucket: Decimal(str(after_state["funding_remaining"].get(bucket, "0")))
            - before_free[bucket] for bucket in funding_buckets}
        if actual_delta != expected_target_delta:
            raise AssertionError(f"standing reconciliation applied a different per-bucket target delta: {actual_delta}")
        if actual_after != pair_funding:
            raise AssertionError("standing reconciliation did not leave exactly the planned pair funding available")
        standing_record = after_state["source_history"][-1].get("continuation_working_allocation", {})
        recorded_delta = {bucket: Decimal(str(value)) for bucket, value in
            standing_record.get("incremental_funding_usd", {}).items()}
        if recorded_delta != expected_increment:
            raise AssertionError("standing reconciliation history does not record exact component funding")
        recorded_before = {bucket: Decimal(str(value)) for bucket, value in
            standing_record.get("funding_before_usd", {}).items()}
        recorded_after = {bucket: Decimal(str(value)) for bucket, value in
            standing_record.get("funding_after_reconciliation_usd", {}).items()}
        recorded_withdrawal = {bucket: Decimal(str(value)) for bucket, value in
            standing_record.get("unused_funding_withdrawn_usd", {}).items()}
        expected_withdrawal = {bucket: max(before_free.get(bucket, Decimal("0"))
            - actual_after[bucket], Decimal("0")) for bucket in funding_buckets}
        if (recorded_before != before_free or recorded_after != actual_after
                or recorded_withdrawal != expected_withdrawal):
            raise AssertionError("standing reconciliation history does not account for surplus withdrawal")
        for state_key in ("reservations", "events", "claims", "campaign_claims"):
            if after_state.get(state_key) != before_state.get(state_key):
                raise AssertionError(f"standing funding reconciliation changed existing {state_key}")
        for history_key in ("history", "source_history"):
            prefix = before_state.get(history_key, [])
            if after_state.get(history_key, [])[:len(prefix)] != prefix:
                raise AssertionError(f"standing reconciliation changed the existing {history_key} prefix")
        if len(after_state["source_history"]) != len(before_state["source_history"]) + 1:
            raise AssertionError("standing funding transaction must append exactly one source-history record")
        replay_before = Path(stage["ledger_path"]).read_bytes()
        replay_result = temp_ledger.reconcile_cost_source(
            standing_candidate_costs, standing_review_evidence,
            continuation_working_allocation_amendment=standing_source_ref,
            financial_plans=financial_plans)
        if (Path(stage["ledger_path"]).read_bytes() != replay_before
                or replay_result["revision"] != after_state["revision"]):
            raise AssertionError("exact standing funding replay was not byte-identical and idempotent")
        if original_snapshot_path.read_bytes() != standing_snapshot_source_bytes:
            raise AssertionError("TEMP standing funding transaction modified the original closed snapshot")
        print("STANDING_FUNDING_TEMP_RESULT=" + json.dumps({
            "status": ("funding_only_passed_full_chain_not_run" if not standing_continue_chain
                else "funding_and_idempotence_passed_full_chain_continuing"),
            "baseline_sha256": hashlib.sha256(standing_snapshot_source_bytes).hexdigest(),
            "synthetic_source_sha256": standing_source_ref["sha256"],
            "pre_revision": before_revision, "post_revision": after_state["revision"],
            "incremental_funding_usd": {key: str(value) for key, value in actual_delta.items()},
            "replay_idempotent": True, "live_provider_calls": 0}, sort_keys=True))
        if not standing_continue_chain:
            return

    if v2_pair_reuse_temp:
        # Exercise production DRAFT preparation output through the genuine
        # financial validator and locked reserve API on a second disposable
        # copy. The typed card is synthetic and scoped only to these six TEMP
        # identities; no provider runner is invoked by this proof.
        from cloud_network_benchmark.admission import BudgetLedger
        from cloud_network_benchmark.financial_controls import validate_paid_financial_plan
        from cloud_network_benchmark.lifecycle_runtime import build_admission_request
        proof_dir = tmp_path / "v2-identical-pair-reservation"
        proof_dir.mkdir(mode=0o700)
        proof_path = proof_dir / "ledger.json"
        _install_exact_temp_ledger_snapshot(copied_ledger_path, proof_path,
            scope_id=stage["scope_id"])
        proof_book = BudgetLedger(proof_path, scope_id=stage["scope_id"], utc_now=lambda: now,
            monotonic_now=time.monotonic, controller_session_id=stage["controller_session_id"])
        proof_state = proof_book._read()
        if proof_state["funding_remaining"] != expected_restored_free:
            raise AssertionError("separate TEMP reserve fixture did not start with exact restored funds")
        card_ref = {"evidence_id": "SYNTHETIC-TEMP-ONLY-V2-PAIR-CARD",
            "source_path": str(card_path),
            "source_sha256": hashlib.sha256(card_path.read_bytes()).hexdigest()}
        proof_inputs = []
        for entry in stage["entries"]:
            runtime = load_runtime_config(Path(entry["runtime_config_path"]),
                selected_providers=set(entry["run_ids"]), allow_missing_approval_evidence=True)
            runtime["approval_evidence"] = {key: card_ref for key in
                ("paid_authorization", "f10_offline", "quota_review")}
            parent, children = load_initialized_campaign(Path(entry["parent_manifest_path"]),
                repository_root=repository_root, config_path=Path(entry["config_path"]))
            campaign, _ = resolve_campaign(Path(entry["config_path"]), repository_root)
            costs = load_cost_inputs(Path(entry["cost_inputs_path"]))
            request_value, plan_value = build_admission_request(campaign=campaign,
                parent=parent, children=children, costs=costs, runtime=runtime,
                ledger_state=proof_book._read(),
                controller_session_id=stage["controller_session_id"])
            reservation_id = next(member["reservation_id"] for member in __import__(
                "cloud_network_benchmark.v2_precreation_pair", fromlist=["PAIR"]).PAIR
                if member["scenario"] == entry["entry_id"].replace("V-", ""))
            expected_moves = retained["reservations"][reservation_id]["funding_moves"]
            if {key: str(value) for key, value in plan_value.funding.items()} != expected_moves:
                raise AssertionError("prepared DRAFT funding differs from its exact original reservation buckets")
            financial_snapshot = validate_paid_financial_plan(plan_value, request_value,
                scope_id=stage["scope_id"], now=now)
            if financial_snapshot is None:
                raise AssertionError("DRAFT did not pass the real paid financial plan validator")
            original_financial = retained["reservations"][reservation_id]["financial"]
            if financial_snapshot["providers_eur"] != original_financial["providers_eur"]:
                raise AssertionError("generated DRAFT per-provider EUR liabilities differ from the retained equal pair")
            if financial_snapshot["gross_eur"] != original_financial["gross_eur"]:
                raise AssertionError("generated DRAFT total EUR liability differs from the retained equal pair")
            proof_inputs.append((request_value, plan_value))
        if len(proof_inputs) != 2 or sum(len(item[1].child_identities) for item in proof_inputs) != 6:
            raise AssertionError("production DRAFT did not bind exactly two parents and six children")

        # Changed case and added funding are rejected by the same real reserve
        # path without persisting any state.
        proof_before_negative = proof_path.read_bytes()
        base_request, base_plan = proof_inputs[0]
        changed = base_request.model_copy(update={"campaign_id": "SYNTHETIC-CHANGED-CASE"})
        if proof_book.reserve(changed, plan=base_plan).status != "rejected":
            raise AssertionError("changed case unexpectedly passed production admission")
        extra = dict(base_plan.funding)
        extra["primary"] = Decimal(extra["primary"]) + Decimal("0.01")
        from dataclasses import replace
        if proof_book.reserve(base_request, plan=replace(base_plan, funding=extra)).status != "rejected":
            raise AssertionError("additional funding unexpectedly passed production admission")
        if proof_path.read_bytes() != proof_before_negative:
            raise AssertionError("negative reserve cases changed the TEMP ledger")

        # Put an unused, source-valid DRAFT request against a separately
        # locked TEMP copy with an unresolved historical cleanup. It has no
        # claim yet, so cleanup rejection cannot be an idempotent replay.
        from cloud_network_benchmark.admission import Reconciliation
        from cloud_network_benchmark.contracts.common import Provider
        open_dir = tmp_path / "v2-open-cleanup-negative"
        open_dir.mkdir(mode=0o700)
        open_path = open_dir / "ledger.json"
        _install_exact_temp_ledger_snapshot(copied_ledger_path, open_path,
            scope_id=stage["scope_id"])
        open_book = BudgetLedger(open_path, scope_id=stage["scope_id"], utc_now=lambda: now,
            monotonic_now=time.monotonic, controller_session_id=stage["controller_session_id"])
        open_state = open_book._read()
        blocker_id = next((rid for rid, record in open_state["reservations"].items()
            if not record.get("financial_terminal_state")
            and not record.get("financial_cancellation")
            and record.get("cleanup_open") is False
            and "aws" in record.get("plan", {}).get("providers", [])), None)
        if blocker_id is None:
            raise AssertionError("strict TEMP ledger has no nonterminal reservation for cleanup-negative setup")
        marker = tmp_path / "SYNTHETIC-TEMP-CLEANUP-OPEN.txt"
        marker.write_text("SYNTHETIC TEMP ONLY; cleanup remains unresolved.\n")
        open_book.reconcile(Reconciliation(event_id="synthetic-open-cleanup-v2-pair",
            reservation_id=blocker_id, provider=Provider.AWS,
            source_sha256=hashlib.sha256(marker.read_bytes()).hexdigest(),
            source_path=str(marker), occurred_at=now, billable_resources_present=True,
            cleanup_status_reported=True))
        open_before = open_path.read_bytes()
        open_rejection = open_book.reserve(proof_inputs[0][0], plan=proof_inputs[0][1])
        if open_rejection.status != "rejected" or open_rejection.reasons != ("cleanup_open",):
            raise AssertionError(f"unused valid request was not rejected for open cleanup: {open_rejection}")
        if open_path.read_bytes() != open_before:
            raise AssertionError("open-cleanup refusal changed the TEMP ledger")

        reserved = []
        for request_value, plan_value in proof_inputs:
            decision_value = proof_book.reserve(request_value, plan=plan_value)
            if decision_value.status != "reserved":
                raise AssertionError(f"identical DRAFT pair reservation failed: {decision_value.reasons}")
            reserved.append(decision_value.evidence.reservation_id.value)
        if proof_book._read()["funding_remaining"] != original_free:
            raise AssertionError("identical DRAFT pair failed to return free balances to pre-v2 values")
        if len(set(reserved)) != 2:
            raise AssertionError("production reserve did not create two distinct parent rows")

    # Preserve the canonical $300/$250/$50 raw USD labels while using the
    # source-bound synthetic EUR 400 O2 card only for offline admission.
    # Launch readiness and live financial authority remain out of scope.
    bundle_path = Path(settings["state_root"]) / "operator-chain-draft.json"
    create_draft_bundle(plan={"batch_id": "fixed-pre-day-v1"},
        stages=[stage], output_path=bundle_path,
        missing_prerequisites={stage["stage_id"]: ["paid_authorization"]},
        preparer=prepare_stage)
    draft = load_and_verify_draft(bundle_path)
    machine_authority_path = None
    if machine_plan_mode:
        from cloud_network_benchmark.acceptance_plan_authority import build_authority_payload
        frozen_acceptance = next(row for row in draft["stages"] if row["stage_id"] == stage["stage_id"])
        validity = {"not_before_utc": "2020-01-01T00:00:00+00:00",
            "not_after_utc": "2035-01-01T00:00:00+00:00"}
        proposal = build_authority_payload(draft=draft, stage=frozen_acceptance,
            repository_root=repository_root, validity_utc=validity)
        authority_id = "SYNTHETIC-TEST-ONLY-PAIRED-S1-S3"
        decision_source = {"decision": "approved", "authority_id": authority_id,
            "stage_id": proposal["stage_id"], "draft_sha256": proposal["draft_sha256"],
            "scope_sha256": proposal["scope_sha256"],
            "implementation_source_sha256": proposal["implementation_source_sha256"],
            "test_only": True}
        decision_path = Path(settings["state_root"]) / "synthetic-human-decision.json"
        decision_path.write_text(json.dumps(decision_source, sort_keys=True), encoding="utf-8")
        decision_sha = hashlib.sha256(decision_path.read_bytes()).hexdigest()
        authority = {**proposal, "approval_status": "approved", "authority_id": authority_id,
            "decision_source_path": str(decision_path), "decision_source_sha256": decision_sha}
        machine_authority_path = Path(settings["state_root"]) / "synthetic-machine-authority.json"
        machine_authority_path.write_text(json.dumps(authority, sort_keys=True), encoding="utf-8")
        from cloud_network_benchmark.acceptance_plan_authority import validate_activation_authority
        validate_activation_authority(path=machine_authority_path, draft=draft,
            stage=frozen_acceptance, repository_root=repository_root)
    assert draft["stages"][0]["stage_id"] == stage["stage_id"]
    assert draft["stages"][0]["failure_waiver"]["not_tested"] == [
        "V-A-FAIL", "V-Z-FAIL", "V-G-FAIL"]
    cost_payload = json.loads(Path(stage["cost_input_path"]).read_text())
    if native_history:
        assert "normalization" not in cost_payload
    else:
        assert cost_payload["normalization"]["reserve_release"] == reserve_request

    # The generated Azure cleanup cohort is a source-bound auxiliary input to
    # actual frozen activation. Its synthetic card authorizes only this offline
    # fixture and is not human or provider authority.
    aux_scope_ref = stage["azure_auxiliary_cleanup_scope"]
    aux_scope_path = Path(aux_scope_ref["path"])
    aux_scope = json.loads(aux_scope_path.read_text())
    aux_decision = tmp_path / "SYNTHETIC-AZURE-CLEANUP-DECISION.md"
    aux_decision.write_text("SYNTHETIC OFFLINE ONLY; no Azure cleanup authority.\n")
    aux_card_path = Path(stage["approval_refs"]["azure_shared_cleanup"])
    synthetic_now = now
    aux_card = {"schema_version": 1, "approval_status": "approved",
        "action": "delete_exact_auto_created_network_watcher_and_empty_parent",
        "profile": aux_scope["profile"], "cohort_id": aux_scope["cohort_id"],
        "subscription_id": aux_scope["subscription_id"], "region": aux_scope["region"],
        "resource_group_id": aux_scope["resource_group_id"], "watcher_id": aux_scope["watcher_id"],
        "cohort_manifest_path": str(aux_scope_path), "cohort_manifest_sha256": aux_scope_ref["sha256"],
        "owners": aux_scope["owners"],
        "expected_watcher_create_caller": "00000000-0000-0000-0000-000000000001",
        "expected_owned_write_caller": "00000000-0000-0000-0000-000000000002",
        "maximum_leaf_deletes": 1, "maximum_group_deletes": 1,
        "source_path": str(aux_scope_path), "source_sha256": aux_scope_ref["sha256"],
        "decision_source_path": str(aux_decision),
        "decision_source_sha256": hashlib.sha256(aux_decision.read_bytes()).hexdigest(),
        "approved_by": "SYNTHETIC OFFLINE ONLY", "approved_at_utc": synthetic_now.isoformat(),
        "not_before_utc": (synthetic_now - timedelta(minutes=1)).isoformat(),
        "not_after_utc": (synthetic_now + timedelta(days=1)).isoformat()}
    aux_card_path.parent.mkdir(parents=True, exist_ok=True)
    aux_card_path.write_text(json.dumps(aux_card, sort_keys=True) + "\n")

    # Enter the public frozen activation, actual supervisor/CLI code and the
    # reviewed per-provider command and Terraform-plan boundaries.
    import yaml
    from cloud_network_benchmark import lifecycle_adapters, lifecycle_cli, lifecycle_remote
    from cloud_network_benchmark import admission as admission_module
    from cloud_network_benchmark.admission import BudgetLedger
    from cloud_network_benchmark import gcs_archive
    from cloud_network_benchmark.plan_disclosure import _provider_mirror_snapshot
    from tests.support.reduced_command_router import ReducedCommandRouter
    from tests.support.reduced_plan_protocol import ReducedPlanProtocol
    from tests.unit.test_gcs_archive import FakeGCS
    from tests.integration import test_f09_multi_provider_factory as lifecycle_fixture
    from tests.integration import test_f09_aws_runtime_factory as aws_fixture

    # Record real lock wait/hold times for this one synthetic acceptance ledger.
    # This observes the unchanged five-second production timeout and never
    # changes locking behavior or the other campaign/provider locks.
    ledger_path_for_trace = Path(settings["ledger"]["path"])
    if not ledger_path_for_trace.exists():
        # DRAFT preparation intentionally leaves the ledger absent. The lock
        # observer below needs the same production-initialized TEMP ledger
        # that activation would create; native-history modes have already
        # installed their exact snapshot above.
        from cloud_network_benchmark.admission import BudgetLedger, load_cost_inputs
        ledger_inputs = load_cost_inputs(Path(stage["cost_input_path"]))
        BudgetLedger(ledger_path_for_trace, scope_id=stage["scope_id"],
            utc_now=lambda: now, monotonic_now=time.monotonic,
            controller_session_id=stage["controller_session_id"]).initialize(ledger_inputs)
    ledger_path_for_trace = ledger_path_for_trace.resolve(strict=True)
    if not ledger_path_for_trace.is_relative_to(tmp_path.resolve(strict=True)):
        raise AssertionError("lock timing observer must bind to the unique pytest TEMP ledger")
    ledger_lock_path = ledger_path_for_trace.with_name(ledger_path_for_trace.name + ".lock")
    ledger_lock_stat = ledger_lock_path.stat()
    ledger_lock_events = []
    ledger_lock_guard = threading.Lock()
    ledger_lock_waits = {}
    ledger_lock_holds = {}
    ledger_lock_thread_cpu = {}
    ledger_lock_source_caches = {}
    ledger_lock_callers = {}
    ledger_release_context = {}
    # Test-only attribution: identify which real provider-stage callback owns a
    # ledger lock wait, and retain its untouched returned outcome for diagnosis.
    ledger_operation_context = threading.local()
    retrieve_stage_observations = []
    import fcntl as real_fcntl
    original_ledger_flock = real_fcntl.flock
    import traceback

    def public_ledger_api_frame():
        public_methods = {"inspect", "check_stage_fit", "debit_result_transfer",
            "claim_creation", "reconcile", "reserve", "initialize"}
        for frame in reversed(traceback.extract_stack(limit=32)):
            if (frame.filename.endswith("/cloud_network_benchmark/admission.py")
                    and frame.name in public_methods):
                return {"file": "admission.py", "function": frame.name,
                    "line": frame.lineno}
        return None

    def source_cache_metrics():
        from cloud_network_benchmark.financial_controls import _SOURCE_VALIDATION_CACHE
        cache = _SOURCE_VALIDATION_CACHE.get()
        if cache is None:
            return None
        return {"source_count": len(cache["bytes"]), "source_bytes": cache["bytes_total"],
            "parsed_json_count": len(cache["json"]),
            "stored_commitment_rows": len(cache["stored_commitments"]),
            "uncached_source_reads": cache["uncached_source_read_count"]}

    def observed_ledger_flock(fd, operation):
        try:
            info = os.fstat(fd)
            is_target = (info.st_dev, info.st_ino) == (ledger_lock_stat.st_dev, ledger_lock_stat.st_ino)
        except OSError:
            is_target = False
        if not is_target:
            return original_ledger_flock(fd, operation)
        thread_id = threading.get_ident()
        key = (fd, thread_id)
        if operation & real_fcntl.LOCK_EX:
            caller = public_ledger_api_frame()
            now_real = time.perf_counter()
            with ledger_lock_guard:
                started = ledger_lock_waits.setdefault(key, now_real)
                ledger_lock_callers[key] = caller
            try:
                result = original_ledger_flock(fd, operation)
            except BlockingIOError:
                now_real = time.perf_counter()
                elapsed = now_real - started
                if elapsed >= 4.75:
                    with ledger_lock_guard:
                        ledger_lock_events.append({"event": "acquire_timeout_edge",
                            "thread": threading.current_thread().name, "thread_id": thread_id,
                            "real_perf_seconds": now_real,
                            "wait_seconds": elapsed,
                            "public_api": caller,
                            "provider_stage": getattr(ledger_operation_context, "value", None)})
                raise
            now_real = time.perf_counter()
            with ledger_lock_guard:
                ledger_lock_waits.pop(key, None)
                ledger_lock_holds[key] = now_real
                ledger_lock_thread_cpu[key] = time.thread_time()
                if now_real - started >= 0.01:
                    ledger_lock_events.append({"event": "acquired", "thread": threading.current_thread().name,
                        "thread_id": thread_id, "real_perf_seconds": now_real,
                        "wait_seconds": now_real - started,
                        "public_api": caller,
                        "provider_stage": getattr(ledger_operation_context, "value", None)})
            return result
        if operation & real_fcntl.LOCK_UN:
            now_real = time.perf_counter()
            with ledger_lock_guard:
                held_from = ledger_lock_holds.pop(key, None)
                thread_cpu_from = ledger_lock_thread_cpu.pop(key, None)
                caller = ledger_lock_callers.pop(key, None)
            result = original_ledger_flock(fd, operation)
            if held_from is not None:
                released_at = time.perf_counter()
                released_thread_cpu = time.thread_time()
                context = ledger_release_context.pop(key, {})
                with ledger_lock_guard:
                    ledger_lock_events.append({"event": "released", "thread": threading.current_thread().name,
                        "thread_id": thread_id, "real_perf_seconds": released_at,
                        "held_seconds": released_at - held_from,
                        "held_thread_cpu_seconds": (released_thread_cpu - thread_cpu_from
                            if thread_cpu_from is not None else None),
                        "public_api": caller,
                        "source_cache": context.get("source_cache"),
                        "provider_stage": getattr(ledger_operation_context, "value", None)})
                # Synthetic command/archive boundaries complete immediately.
                # Yield beyond the production lock's 10 ms poll interval after
                # the real unlock so queued TEMP-ledger workers can run.
                time.sleep(0.02)
            return result
        return original_ledger_flock(fd, operation)

    original_begin_ledger_source_scope = admission_module._begin_ledger_source_validation_scope

    # Observe the in-process FIFO wait separately from flock. The production
    # lock deadline is shared by both, so a timeout here never reaches flock.
    original_ledger_lock_gate = admission_module._ledger_lock_gate

    class ObservedLedgerLockGate:
        def __init__(self, gate):
            self.gate = gate

        def enter(self, deadline):
            started = time.perf_counter()
            with self.gate.condition:
                queue_ahead = max(0, self.gate.next_ticket - self.gate.serving_ticket)
            caller = public_ledger_api_frame()
            try:
                ticket = self.gate.enter(deadline)
            except BaseException as exc:
                elapsed = time.perf_counter() - started
                with ledger_lock_guard:
                    ledger_lock_events.append({"event": "fifo_enter_error",
                        "thread": threading.current_thread().name,
                        "thread_id": threading.get_ident(),
                        "real_perf_seconds": time.perf_counter(),
                        "wait_seconds": elapsed, "queue_ahead": queue_ahead,
                        "exception_type": type(exc).__name__, "public_api": caller,
                        "provider_stage": getattr(ledger_operation_context, "value", None)})
                raise
            elapsed = time.perf_counter() - started
            if elapsed >= 0.01:
                with ledger_lock_guard:
                    ledger_lock_events.append({"event": "fifo_entered",
                        "thread": threading.current_thread().name,
                        "thread_id": threading.get_ident(),
                        "real_perf_seconds": time.perf_counter(),
                        "wait_seconds": elapsed, "queue_ahead": queue_ahead,
                        "public_api": caller,
                        "provider_stage": getattr(ledger_operation_context, "value", None)})
            return ticket

        def cancel(self, ticket):
            return self.gate.cancel(ticket)

        def release(self, ticket):
            return self.gate.release(ticket)

    def observed_ledger_lock_gate(fd):
        gate = original_ledger_lock_gate(fd)
        try:
            info = os.fstat(fd)
            is_target = (info.st_dev, info.st_ino) == (ledger_lock_stat.st_dev,
                ledger_lock_stat.st_ino)
        except OSError:
            is_target = False
        return ObservedLedgerLockGate(gate) if is_target else gate

    monkeypatch.setattr(admission_module, "_ledger_lock_gate", observed_ledger_lock_gate)

    def observed_begin_ledger_source_scope():
        token = original_begin_ledger_source_scope()
        thread_id = threading.get_ident()
        with ledger_lock_guard:
            matching = [key for key in ledger_lock_holds if key[1] == thread_id]
            if len(matching) == 1:
                from cloud_network_benchmark.financial_controls import _SOURCE_VALIDATION_CACHE
                ledger_lock_source_caches[matching[0]] = _SOURCE_VALIDATION_CACHE.get()
        return token

    original_release_ledger_lock = admission_module._release_ledger_lock

    def observed_release_ledger_lock(fd):
        try:
            info = os.fstat(fd)
            is_target = (info.st_dev, info.st_ino) == (ledger_lock_stat.st_dev,
                ledger_lock_stat.st_ino)
        except OSError:
            is_target = False
        if is_target:
            key = (fd, threading.get_ident())
            with ledger_lock_guard:
                cache = ledger_lock_source_caches.pop(key, None)
            if cache is None:
                cache_metrics = source_cache_metrics()
            else:
                cache_metrics = {"source_count": len(cache["bytes"]),
                    "source_bytes": cache["bytes_total"],
                    "parsed_json_count": len(cache["json"]),
                    "stored_commitment_rows": len(cache["stored_commitments"]),
                    "uncached_source_reads": cache["uncached_source_read_count"]}
            ledger_release_context[key] = {"source_cache": cache_metrics}
        return original_release_ledger_lock(fd)

    monkeypatch.setattr(admission_module, "fcntl", SimpleNamespace(flock=observed_ledger_flock,
        LOCK_EX=real_fcntl.LOCK_EX, LOCK_NB=real_fcntl.LOCK_NB, LOCK_UN=real_fcntl.LOCK_UN))
    monkeypatch.setattr(admission_module, "_begin_ledger_source_validation_scope",
        observed_begin_ledger_source_scope)
    monkeypatch.setattr(admission_module, "_release_ledger_lock", observed_release_ledger_lock)

    original_remote_stage_builder = lifecycle_remote.build_provider_remote_stages
    def observe_retrieve_stage(provider, action):
        def wrapped(*args, **kwargs):
            previous = getattr(ledger_operation_context, "value", None)
            context = {"provider": str(provider), "stage": "retrieve",
                "thread": threading.current_thread().name}
            ledger_operation_context.value = context
            started = time.perf_counter()
            try:
                outcome = action(*args, **kwargs)
                retrieve_stage_observations.append({"provider": str(provider),
                    "stage": "retrieve", "thread": threading.current_thread().name,
                    "elapsed_seconds": time.perf_counter() - started,
                    "outcome_type": f"{type(outcome).__module__}.{type(outcome).__qualname__}",
                    "outcome_repr": repr(outcome)})
                return outcome
            except BaseException as exc:
                retrieve_stage_observations.append({"provider": str(provider),
                    "stage": "retrieve", "thread": threading.current_thread().name,
                    "elapsed_seconds": time.perf_counter() - started,
                    "exception_type": f"{type(exc).__module__}.{type(exc).__qualname__}",
                    "exception_repr": repr(exc),
                    "traceback": "".join(traceback.format_exception(exc))})
                raise
            finally:
                ledger_operation_context.value = previous
        return wrapped

    def observe_remote_stage_builder(*args, **kwargs):
        from dataclasses import replace
        stages = original_remote_stage_builder(*args, **kwargs)
        provider = kwargs.get("provider", "unknown")
        return replace(stages, retrieve=observe_retrieve_stage(provider, stages.retrieve))

    monkeypatch.setattr(lifecycle_remote, "build_provider_remote_stages", observe_remote_stage_builder)

    def save_ledger_lock_trace():
        with ledger_lock_guard:
            events = list(ledger_lock_events[-300:])
        target = tmp_path / "ledger-lock-timing.json"
        target.write_text(json.dumps({"scope": "synthetic acceptance TEMP ledger only",
            "lock_path": str(ledger_lock_path), "lock_inode": [ledger_lock_stat.st_dev,
                ledger_lock_stat.st_ino], "production_timeout_seconds": 5.0,
            "events": events, "retrieve_stage_observations": retrieve_stage_observations},
            sort_keys=True) + "\n", encoding="utf-8")
        print("ACTUAL_LEDGER_LOCK_TIMING=" + json.dumps({"path": str(target),
            "target_lock_events": len(events), "events": events,
            "retrieve_stage_observations": retrieve_stage_observations}, sort_keys=True))

    request.addfinalizer(save_ledger_lock_trace)

    archive_publish_errors = []
    original_publish_guest_archive_parts = gcs_archive.publish_guest_archive_parts

    def observe_archive_publish(*args, **kwargs):
        try:
            return original_publish_guest_archive_parts(*args, **kwargs)
        except BaseException as exc:
            archive_publish_errors.append({"error": repr(exc),
                "cause_chain": [{"type": type(item).__name__, "error": str(item)}
                    for item in _exception_chain(exc)],
                "traceback": "".join(traceback.format_exception(exc))})
            raise

    def _exception_chain(error):
        seen = set()
        while error is not None and id(error) not in seen:
            seen.add(id(error))
            yield error
            error = error.__cause__ or error.__context__

    monkeypatch.setattr(gcs_archive, "publish_guest_archive_parts", observe_archive_publish)

    # The two provider fixtures share one bounded high-water clock based on
    # the current instant. Provider/module-local clock adapters stay local.
    # Preparation can create the second parent's initialized manifests after
    # the test's rounded wall-clock anchor. Start the lifecycle fixture at the
    # latest real initialization timestamp, then let its shared elapsed offset
    # advance every lifecycle event from that same point.
    bounded_now = lifecycle_clock_base
    monkeypatch.setattr(lifecycle_fixture, "NOW", bounded_now)
    monkeypatch.setattr(aws_fixture, "NOW", bounded_now)
    lifecycle_clock = lifecycle_fixture.Clock()
    real_monotonic = time.monotonic
    lifecycle_clock.utc_now = lambda: bounded_now + timedelta(seconds=lifecycle_clock._offset())
    lifecycle_clock.monotonic = lambda: real_monotonic() + lifecycle_clock._offset()
    original_clock_sleep = lifecycle_clock.sleep

    def bounded_clock_sleep(seconds):
        original_clock_sleep(seconds)
        # Give concurrent provider workers a scheduling opportunity while
        # preserving the fixture clock's original finite time advancement.
        time.sleep(min(max(float(seconds), 0.0), 0.005))

    lifecycle_clock.sleep = bounded_clock_sleep
    lifecycle_fixture._bridge_gcp_monotonic(monkeypatch, lifecycle_clock)

    # Observe the real stage-fit decision so a fixture timing failure includes
    # its exact inputs and reasons. This wrapper returns the original decision.
    fit_trace = []
    original_check_stage_fit = BudgetLedger.check_stage_fit

    def observe_stage_fit(ledger, reservation_id, *, stage, remaining):
        decision = original_check_stage_fit(ledger, reservation_id,
            stage=stage, remaining=remaining)
        fit_trace.append({"reservation_id": reservation_id, "stage": stage,
            "monotonic_now": ledger.monotonic_now(), "utc_now": ledger.utc_now().isoformat(),
            "remaining": dict(vars(remaining)), "eligible": decision.eligible,
            "reasons": list(decision.reason_codes),
            "effective_deadline": (None if decision.effective_deadline is None
                else decision.effective_deadline.isoformat())})
        return decision

    monkeypatch.setattr(BudgetLedger, "check_stage_fit", observe_stage_fit)

    transfer_debit_trace = []
    original_debit_result_transfer = BudgetLedger.debit_result_transfer

    def observe_transfer_debit(ledger, reservation_id, *, provider, attempt_id, maximum_payload_bytes):
        allowed = original_debit_result_transfer(ledger, reservation_id,
            provider=provider, attempt_id=attempt_id,
            maximum_payload_bytes=maximum_payload_bytes)
        if not allowed:
            state = ledger.inspect()
            record = state.get("reservations", {}).get(reservation_id, {})
            transfer = record.get("result_transfer", {}).get(str(getattr(provider, "value", provider)), {})
            from cloud_network_benchmark.financial_controls import (
                FinancialError, revalidate_financial_record)
            try:
                revalidate_financial_record(record, state=state, now=ledger.utc_now(),
                    end=datetime.fromisoformat(record["evidence"]["expires_at"]["value"]),
                    existing_retrieval=True)
                financial_recheck = {"status": "accepted"}
            except FinancialError as exc:
                financial_recheck = {"status": "rejected", "reason": exc.reason}
            transfer_debit_trace.append({"reservation_id": reservation_id,
                "provider": str(getattr(provider, "value", provider)),
                "attempt_id": attempt_id, "maximum_payload_bytes": maximum_payload_bytes,
                "execution_scope": record.get("execution_scope"),
                "session_matches": record.get("session") == ledger.controller_session_id,
                "lifecycle_terminal": record.get("lifecycle_terminal"),
                "terminal_released": record.get("terminal_released"),
                "financial_terminal_state": record.get("financial_terminal_state"),
                "provider_cleanup": record.get("provider_cleanup", {}).get(str(getattr(provider, "value", provider))),
                "budget_blocked": state.get("budget_blocked"),
                "cleanup_blocked": state.get("cleanup_blocked"),
                "financial_recheck": financial_recheck,
                "debited_bytes": transfer.get("debited_bytes"),
                "payload_limit_bytes": transfer.get("payload_limit_bytes"),
                "existing_attempt_bytes": transfer.get("attempts", {}).get(attempt_id)})
        return allowed

    monkeypatch.setattr(BudgetLedger, "debit_result_transfer", observe_transfer_debit)

    mirror_config = Path("/u/halle/brek/home_at/cnb/tools/provider-mirror-AwkH5Pia/terraform.rc")
    mirror_sha256 = "466d62b03f88f59cad0304a54e15ee420e85d62c15d33082ad25dbe6377e13f5"
    assert mirror_config.is_file() and not mirror_config.is_symlink()
    assert hashlib.sha256(mirror_config.read_bytes()).hexdigest() == mirror_sha256
    monkeypatch.setenv("TF_CLI_CONFIG_FILE", str(mirror_config))
    assert os.environ.get("TF_CLI_CONFIG_FILE") == str(mirror_config)
    mirror_snapshot = _provider_mirror_snapshot()
    assert mirror_snapshot is not None and mirror_snapshot[0] == str(mirror_config)
    assert mirror_snapshot[1] == mirror_sha256

    router = ReducedCommandRouter(remote_root=tmp_path / "native-guest-fixtures",
        repository_root=repository_root, clock=lifecycle_clock)
    azure_diagnostic_path = tmp_path / "azure-create-diagnostic.json"
    azure_diagnostic_lock = threading.Lock()
    azure_diagnostic = {"schema_version": 1, "events": []}
    azure_action_types = {"subscription_preflight", "provider_registration_preflight",
        "expiry_prerequisites", "pair_apply", "pair_output", "image_preflight",
        "image_version_preflight", "vm_image_observation", "host_key_identity"}
    diagnostic_source_files = {"src/cloud_network_benchmark/azure_provider.py",
        "src/cloud_network_benchmark/terraform_plan.py",
        "src/cloud_network_benchmark/orchestration.py",
        "tests/support/reduced_plan_protocol.py",
        "tests/support/reduced_command_router.py",
        "tests/integration/test_azure_provider_flow.py"}

    def safe_exception(exc):
        name = type(exc).__name__
        exception_type = name if name.isascii() and name.isidentifier() else "OtherException"
        frames = []
        for frame in traceback.extract_tb(exc.__traceback__):
            try:
                source_name = Path(frame.filename).resolve().relative_to(
                    Path(repository_root).resolve()).as_posix()
            except ValueError:
                continue
            if source_name in diagnostic_source_files:
                frames.append({"source": source_name, "line": int(frame.lineno)})
        return exception_type, frames[-4:]

    def record_azure_event(event):
        # Rebuild from a fixed schema so no caller can persist paths, command
        # arguments, IDs, payloads, or exception text by accident.
        allowed = {"boundary", "operation", "status", "outcome", "exit_code",
            "exception_type", "frames", "duration_ms", "clock_offset_start_seconds",
            "clock_offset_end_seconds", "result_start_delta_ms", "result_finish_delta_ms",
            "result_duration_seconds", "stdout_is_json", "stderr_nonempty",
            "provider_root_bound", "source_root_bound", "variables_file_bound",
            "binding_succeeded", "plan_response_created", "show_matches_plan",
            "typed_hooks", "hook_provider_matches",
            "typed_deployment", "provider_identity_matches", "provider_failure_count",
            "provider_failure_categories", "expiry_registered", "semantic_category"}
        row = {key: event[key] for key in allowed if key in event}
        with azure_diagnostic_lock:
            azure_diagnostic["events"].append(row)
            azure_diagnostic_path.write_text(json.dumps(azure_diagnostic,
                sort_keys=True, separators=(",", ":")) + "\n", encoding="utf-8")

    router.install_hook_observers(monkeypatch, lifecycle_adapters)
    plan_protocol = ReducedPlanProtocol(repository_root)
    original_binding = plan_protocol._binding

    def observe_plan_binding(request_value, *, require_variables=True):
        if not request_value.action_id.startswith("azure-"):
            return original_binding(request_value, require_variables=require_variables)
        argv = list(request_value.argv)
        cwd = Path(request_value.cwd).resolve(strict=False)
        roots = tuple(Path(root).resolve(strict=False)
            for root in plan_protocol.runtime_roots.get("azure", ()))
        chdir = next((Path(token.split("=", 1)[1]).resolve(strict=False)
            for token in argv if token.startswith("-chdir=")), None)
        var_file = next((Path(token.split("=", 1)[1]).resolve(strict=False)
            for token in argv if token.startswith("-var-file=")), None)
        provider_root_bound = cwd in roots
        source_root_bound = (chdir in {Path(repository_root).resolve() / "terraform/azure/pair",
            Path(repository_root).resolve() / "terraform/azure/expiry"})
        variables_file_bound = (not require_variables or (var_file is not None
            and var_file.is_file() and not var_file.is_symlink()
            and var_file.is_relative_to(cwd)))
        operation = ("terraform_plan" if "plan" in argv else
            "terraform_show" if "show" in argv else "terraform_other")
        started = time.perf_counter()
        offset_start = float(lifecycle_clock._offset())
        try:
            result_value = original_binding(request_value,
                require_variables=require_variables)
        except BaseException as exc:
            exception_type, frames = safe_exception(exc)
            record_azure_event({"boundary": "saved_plan_binding", "operation": operation,
                "status": "raised", "exception_type": exception_type, "frames": frames,
                "duration_ms": round((time.perf_counter() - started) * 1000, 3),
                "clock_offset_start_seconds": round(offset_start, 3),
                "clock_offset_end_seconds": round(float(lifecycle_clock._offset()), 3),
                "provider_root_bound": bool(provider_root_bound),
                "source_root_bound": bool(source_root_bound),
                "variables_file_bound": bool(variables_file_bound),
                "binding_succeeded": False})
            raise
        record_azure_event({"boundary": "saved_plan_binding", "operation": operation,
            "status": "returned", "duration_ms": round((time.perf_counter() - started) * 1000, 3),
            "clock_offset_start_seconds": round(offset_start, 3),
            "clock_offset_end_seconds": round(float(lifecycle_clock._offset()), 3),
            "provider_root_bound": bool(provider_root_bound),
            "source_root_bound": bool(source_root_bound),
            "variables_file_bound": bool(variables_file_bound), "binding_succeeded": True})
        return result_value

    monkeypatch.setattr(plan_protocol, "_binding", observe_plan_binding)
    router.install_plan_protocol(plan_protocol)

    original_router_run = router.run

    def observed_router_run(request_value, *, origin_runner=None):
        if not request_value.action_id.startswith("azure-"):
            return original_router_run(request_value, origin_runner=origin_runner)
        argv = list(request_value.argv)
        command_type = request_value.action_type
        if command_type not in azure_action_types:
            return original_router_run(request_value, origin_runner=origin_runner)
        if command_type == "pair_apply":
            operation = ("terraform_plan" if "plan" in argv else
                "terraform_show" if "show" in argv else
                "terraform_apply" if "apply" in argv else "terraform_other")
        else:
            operation = command_type
        try:
            provider_root_bound = (router._provider_for_request(request_value,
                origin_runner=origin_runner) == "azure"
                and router._leaf_for_request(request_value, "azure",
                    origin_runner=origin_runner) is not None)
        except BaseException:
            provider_root_bound = False
        clock_start = lifecycle_clock.utc_now()
        offset_start = float(lifecycle_clock._offset())
        started = time.perf_counter()
        try:
            result_value = original_router_run(request_value, origin_runner=origin_runner)
        except BaseException as exc:
            exception_type, frames = safe_exception(exc)
            record_azure_event({"boundary": "azure_command", "operation": operation,
                "status": "raised", "exception_type": exception_type, "frames": frames,
                "duration_ms": round((time.perf_counter() - started) * 1000, 3),
                "clock_offset_start_seconds": round(offset_start, 3),
                "clock_offset_end_seconds": round(float(lifecycle_clock._offset()), 3),
                "provider_root_bound": bool(provider_root_bound),
                "plan_response_created": False if operation == "terraform_plan" else None,
                "show_matches_plan": False if operation == "terraform_show" else None})
            raise
        clock_finish = lifecycle_clock.utc_now()
        try:
            json.loads(result_value.stdout)
            stdout_is_json = True
        except (TypeError, ValueError):
            stdout_is_json = False
        outcome = getattr(result_value.outcome, "value", result_value.outcome)
        record_azure_event({"boundary": "azure_command", "operation": operation,
            "status": "returned", "outcome": outcome if outcome in {"succeeded", "failed"} else "other",
            "exit_code": result_value.exit_code,
            "duration_ms": round((time.perf_counter() - started) * 1000, 3),
            "clock_offset_start_seconds": round(offset_start, 3),
            "clock_offset_end_seconds": round(float(lifecycle_clock._offset()), 3),
            "result_start_delta_ms": round((result_value.started_at - clock_start).total_seconds() * 1000, 3),
            "result_finish_delta_ms": round((result_value.finished_at - clock_finish).total_seconds() * 1000, 3),
            "result_duration_seconds": round(float(result_value.duration_seconds), 6),
            "stdout_is_json": stdout_is_json,
            "stderr_nonempty": bool(result_value.stderr),
            "provider_root_bound": bool(provider_root_bound),
            "plan_response_created": True if operation == "terraform_plan" else None,
            "show_matches_plan": True if operation == "terraform_show" else None})
        return result_value

    monkeypatch.setattr(router, "run", observed_router_run)

    observed_azure_hooks = lifecycle_adapters.azure_hooks

    def observe_azure_create_outcome(*args, **kwargs):
        factory_started = time.perf_counter()
        factory_offset = float(lifecycle_clock._offset())
        try:
            hooks = observed_azure_hooks(*args, **kwargs)
        except BaseException as exc:
            exception_type, frames = safe_exception(exc)
            record_azure_event({"boundary": "azure_hook_factory", "operation": "hook_factory",
                "status": "raised", "exception_type": exception_type, "frames": frames,
                "duration_ms": round((time.perf_counter() - factory_started) * 1000, 3),
                "clock_offset_start_seconds": round(factory_offset, 3),
                "clock_offset_end_seconds": round(float(lifecycle_clock._offset()), 3),
                "typed_hooks": False, "hook_provider_matches": False})
            raise
        from cloud_network_benchmark.orchestration import ProviderHooks
        typed_hooks = isinstance(hooks, ProviderHooks)
        provider_match = typed_hooks and hooks.provider == "azure"
        record_azure_event({"boundary": "azure_hook_factory", "operation": "hook_factory",
            "status": "returned", "duration_ms": round((time.perf_counter() - factory_started) * 1000, 3),
            "clock_offset_start_seconds": round(factory_offset, 3),
            "clock_offset_end_seconds": round(float(lifecycle_clock._offset()), 3),
            "typed_hooks": bool(typed_hooks), "hook_provider_matches": bool(provider_match)})
        if not provider_match:
            return hooks
        original_create = hooks.create

        def create_with_diagnostic():
            started = time.perf_counter()
            offset_start = float(lifecycle_clock._offset())
            try:
                value = original_create()
            except BaseException as exc:
                exception_type, frames = safe_exception(exc)
                record_azure_event({"boundary": "azure_provider_create", "operation": "provider_create",
                    "status": "raised", "semantic_category": "exception",
                    "exception_type": exception_type, "frames": frames,
                    "duration_ms": round((time.perf_counter() - started) * 1000, 3),
                    "clock_offset_start_seconds": round(offset_start, 3),
                    "clock_offset_end_seconds": round(float(lifecycle_clock._offset()), 3)})
                raise
            from cloud_network_benchmark.contracts.deployment import ProviderDeploymentOutput
            deployment = getattr(value, "deployment", None)
            typed = isinstance(deployment, ProviderDeploymentOutput)
            provider_match = (typed and getattr(deployment.provider, "value", deployment.provider) == "azure")
            failures = getattr(value, "failures", ())
            failure_categories = []
            for failure in failures if isinstance(failures, (list, tuple)) else ():
                category = getattr(failure, "category", None)
                if isinstance(category, str) and category.isascii() and len(category) <= 64 \
                        and category.replace("_", "").isalnum():
                    failure_categories.append(category)
                else:
                    failure_categories.append("other")
            expiry = getattr(value, "expiry", None)
            expiry_registered = (getattr(expiry, "state", None) == "registered"
                and getattr(getattr(expiry, "provider", None), "value",
                    getattr(expiry, "provider", None)) == "azure")
            semantic_category = ("missing_typed_deployment" if not typed else
                "provider_identity_mismatch" if not provider_match else
                "provider_reported_failures" if failures else
                "expiry_not_registered" if not expiry_registered else "success")
            record_azure_event({"boundary": "azure_provider_create", "operation": "provider_create",
                "status": "returned", "semantic_category": semantic_category,
                "duration_ms": round((time.perf_counter() - started) * 1000, 3),
                "clock_offset_start_seconds": round(offset_start, 3),
                "clock_offset_end_seconds": round(float(lifecycle_clock._offset()), 3),
                "typed_deployment": bool(typed), "provider_identity_matches": bool(provider_match),
                "provider_failure_count": len(failures) if isinstance(failures, (list, tuple)) else -1,
                "provider_failure_categories": failure_categories,
                "expiry_registered": bool(expiry_registered)})
            return value

        try:
            wrapped_hooks = dataclass_replace(hooks, create=create_with_diagnostic)
        except BaseException as exc:
            exception_type, frames = safe_exception(exc)
            record_azure_event({"boundary": "azure_hook_replacement", "operation": "replace_create",
                "status": "raised", "exception_type": exception_type, "frames": frames,
                "typed_hooks": bool(typed_hooks), "hook_provider_matches": bool(provider_match)})
            raise
        record_azure_event({"boundary": "azure_hook_replacement", "operation": "replace_create",
            "status": "returned", "typed_hooks": bool(typed_hooks),
            "hook_provider_matches": bool(provider_match)})
        return wrapped_hooks

    monkeypatch.setattr(lifecycle_adapters, "azure_hooks", observe_azure_create_outcome)
    router.install_command_boundary(monkeypatch)
    fake_gcs = FakeGCS()
    original_runtime_loader = lifecycle_cli.load_runtime_config

    def runtime_loader(*args, **kwargs):
        runtime = original_runtime_loader(*args, **kwargs)
        # ``sleep`` is the documented excluded timing seam in the runtime
        # digest. Bind only the same bounded high-water clock used by the
        # actual lifecycle; leave every serialized DTO field untouched.
        runtime["sleep"] = lifecycle_clock.sleep
        return runtime

    monkeypatch.setattr(lifecycle_cli, "load_runtime_config", runtime_loader)
    import cloud_network_benchmark.gcs_archive as gcs_archive
    original_gcs_factory = gcs_archive.google_cloud_storage_backend

    def offline_gcs_factory(source_settings):
        if (source_settings.get("bucket") != settings["archive_sink"]["bucket"]
                or source_settings.get("controller_quota_evidence_sha256")
                    != settings["archive_sink"]["controller_quota_evidence_sha256"]):
            raise AssertionError("actual archive backend factory received changed source-bound settings")
        return fake_gcs

    monkeypatch.setattr(gcs_archive, "google_cloud_storage_backend", offline_gcs_factory)

    settings_path = tmp_path / "operator-settings.yaml"
    settings_path.write_text(yaml.safe_dump(settings, sort_keys=False), encoding="utf-8")
    routers = _install_cli_output_routers(monkeypatch)
    cli_boundary = _ActualCliPopenBoundary(*routers, run_clock=lifecycle_clock,
        original_popen=subprocess.Popen,
        guest_execution_root=tmp_path / "native-guest-fixtures")
    monkeypatch.setattr(subprocess, "Popen", cli_boundary)
    actual_private_roots = Path(stage["state_root"]) / stage["stage_id"]
    reviewer = _OriginalPlanReviewBoundary(private_root=actual_private_roots,
        checkpoint_root=tmp_path / "original-plan-disclosures", stdout_router=routers[0])
    if not machine_plan_mode:
        reviewer.start()
    else:
        from cloud_network_benchmark import terraform_plan
        def forbidden_manual_review(*_args, **_kwargs):
            raise AssertionError("machine-plan acceptance called await_review")
        monkeypatch.setattr(terraform_plan, "await_review", forbidden_manual_review)
    activation_error = None
    result = None
    try:
        driver = CampaignDriver(clock=lifecycle_clock, sleep=lifecycle_clock.sleep)
        component_only_mode = os.environ.get("CNB_ARCHIVE_DEBIT_COMPONENT_ONLY") == "1"
        mixed_component_mode = os.environ.get("CNB_ARCHIVE_DEBIT_MIXED_COMPONENT_ONLY") == "1"
        if component_only_mode or mixed_component_mode:
            if not machine_plan_mode:
                raise AssertionError("component-only mode requires the existing machine-plan test mode")
            component_ledger_for_component = BudgetLedger(ledger_path_for_trace,
                scope_id=settings["ledger"]["scope_id"], utc_now=lambda: now,
                monotonic_now=time.monotonic,
                controller_session_id=stage["controller_session_id"])

            def component_dispatch(activated_stage):
                import multiprocessing
                before_activation = component_ledger_for_component._read()
                original_reservations = set(before_activation["reservations"])
                component_reservations = driver._pre_admit_acceptance_pair(
                    activated_stage["entries"], activated_stage)
                if len(component_reservations) != 2 or len(set(component_reservations)) != 2:
                    raise AssertionError("component pre-admission did not produce two parent reservations")
                component_ledger = component_ledger_for_component
                after_reserve = component_ledger._read()
                before_component = after_reserve
                if any(after_reserve["reservations"].get(key) != before_activation["reservations"].get(key)
                        for key in original_reservations):
                    raise AssertionError("production pre-admission changed a pre-existing reservation row")
                ledger_temp = Path(settings["ledger"]["path"]).resolve()
                if not ledger_temp.is_relative_to(tmp_path.resolve()):
                    raise AssertionError("component ledger escaped pytest TEMP")
                if mixed_component_mode:
                    from concurrent.futures import ThreadPoolExecutor
                    from cloud_network_benchmark.orchestration import _remaining_f11_allowance
                    runtime_allowances = {}
                    for reservation_id, entry in zip(component_reservations,
                            activated_stage["entries"], strict=True):
                        runtime = load_runtime_config(Path(entry["runtime_config_path"]),
                            selected_providers=set(entry["run_ids"]))
                        runtime_allowances[reservation_id] = _remaining_f11_allowance(
                            runtime["allowance"], "retrieval")
                    clock_now = lifecycle_clock.utc_now()
                    monotonic_base = lifecycle_clock.monotonic()
                    wall_base = time.monotonic()

                    def bounded_utc_now():
                        return clock_now + timedelta(seconds=time.monotonic() - wall_base)

                    def bounded_monotonic_now():
                        return monotonic_base + (time.monotonic() - wall_base)

                    if os.environ.get("CNB_ARCHIVE_DEBIT_PROFILE_ONLY") == "1":
                        import cProfile
                        import pstats

                        def profile_public_ledger_call(label, callback):
                            profiler = cProfile.Profile(timer=time.thread_time)
                            thread_started = time.thread_time()
                            wall_started = time.perf_counter()
                            profiler.enable()
                            try:
                                result = callback()
                            finally:
                                profiler.disable()
                            stats = pstats.Stats(profiler)
                            top = []
                            for (filename, line, function), values in stats.stats.items():
                                if ("/cloud_network_benchmark/" not in filename
                                        or function.startswith("_") or function.startswith("<")):
                                    continue
                                top.append({"file": Path(filename).name, "line": line,
                                    "function": function, "calls": values[0],
                                    "self_cpu_seconds": values[2],
                                    "cumulative_cpu_seconds": values[3]})
                            top.sort(key=lambda item: item["cumulative_cpu_seconds"], reverse=True)
                            return result, {"operation": label,
                                "wall_seconds": time.perf_counter() - wall_started,
                                "thread_cpu_seconds": time.thread_time() - thread_started,
                                "top_functions": top[:18]}

                        profile_reservation = component_reservations[0]
                        profile_ledger = BudgetLedger(ledger_path_for_trace,
                            scope_id=settings["ledger"]["scope_id"], utc_now=bounded_utc_now,
                            monotonic_now=bounded_monotonic_now,
                            controller_session_id=stage["controller_session_id"])
                        profile_fit_result, profile_fit_profile = profile_public_ledger_call(
                            "check_stage_fit", lambda: profile_ledger.check_stage_fit(
                                profile_reservation, stage="retrieval",
                                remaining=runtime_allowances[profile_reservation]))
                        profile_debit_result, profile_debit_profile = profile_public_ledger_call(
                            "debit_result_transfer", lambda: profile_ledger.debit_result_transfer(
                                profile_reservation, provider="aws",
                                attempt_id=f"profile-{profile_reservation}-aws-part",
                                maximum_payload_bytes=1))
                        print("ARCHIVE_DEBIT_PROFILE_RESULTS=" + json.dumps({
                            "fit_eligible": profile_fit_result.eligible,
                            "fit_reason_codes": list(profile_fit_result.reason_codes),
                            "debit_accepted": profile_debit_result}, sort_keys=True))
                        if not profile_fit_result.eligible or profile_debit_result is not True:
                            raise AssertionError("serial profile ledger operations did not pass")
                        after_profile = profile_ledger._read()
                        if any(after_profile["reservations"].get(key)
                                != before_activation["reservations"].get(key)
                                for key in original_reservations):
                            raise AssertionError("serial profile changed a pre-existing reservation row")
                        if (after_profile["funding_remaining"] != before_component["funding_remaining"]
                                or after_profile["source_history"][:len(before_component["source_history"])]
                                    != before_component["source_history"]
                                or after_profile.get("history", [])[:len(before_component.get("history", []))]
                                    != before_component.get("history", [])):
                            raise AssertionError("serial profile changed funding or retained source history")
                        if native_history and Path(native_history_source).read_bytes() != native_history_bytes:
                            raise AssertionError("serial profile changed the pinned native snapshot bytes")
                        print("ARCHIVE_DEBIT_PROFILE_COMPONENT=" + json.dumps({
                            "scope": "component_only_serial_TEMP_ledger_profile_no_provider_or_cleanup",
                            "fit": profile_fit_result.eligible,
                            "debit": profile_debit_result,
                            "profiles": [profile_fit_profile, profile_debit_profile]},
                            sort_keys=True))
                        print("SERIAL_PROFILE_COMPONENT_ONLY_COMPLETE")
                        return {"component_only": True, "profile_only": True}
                    def mixed_worker(path, scope_id, session_id, reservation_id,
                            provider, remaining, shape):
                        def utc_now():
                            return clock_now + timedelta(
                                seconds=time.monotonic() - wall_base)
                        def monotonic_now():
                            return monotonic_base + (time.monotonic() - wall_base)
                        ledger = BudgetLedger(Path(path), scope_id=scope_id,
                            utc_now=utc_now, monotonic_now=monotonic_now,
                            controller_session_id=session_id)
                        active_lock_operation = {"label": None}
                        lock_events = []
                        original_lock = ledger._lock
                        active_lock_acquisition = {"value": None}

                        def observed_lock(*args, **kwargs):
                            started = time.perf_counter()
                            try:
                                fd = original_lock(*args, **kwargs)
                                acquired = time.perf_counter()
                                from cloud_network_benchmark.financial_controls import (
                                    _SOURCE_VALIDATION_CACHE)
                                import traceback
                                public_frames = [frame for frame in traceback.extract_stack(limit=24)
                                    if frame.filename.endswith("/cloud_network_benchmark/admission.py")
                                    and frame.name in {"check_stage_fit", "debit_result_transfer"}]
                                caller = ({"file": "admission.py", "function": public_frames[-1].name,
                                    "line": public_frames[-1].lineno} if public_frames else None)
                                active_lock_acquisition["value"] = {
                                    "operation": active_lock_operation["label"],
                                    "thread_id": threading.get_ident(),
                                    "acquired_at": acquired,
                                    "source_cache": _SOURCE_VALIDATION_CACHE.get(),
                                    "public_caller": caller}
                                lock_events.append({"operation": active_lock_operation["label"],
                                    "wait_seconds": acquired - started,
                                    "hold_seconds": None, "result": "acquired",
                                    "public_caller": caller})
                                return fd
                            except BaseException as exc:
                                lock_events.append({"operation": active_lock_operation["label"],
                                    "wait_seconds": time.perf_counter() - started,
                                    "hold_seconds": None, "result": type(exc).__name__,
                                    "source_cache": None})
                                raise

                        ledger._lock = observed_lock

                        def measured_call(label, callback):
                            active_lock_operation["label"] = label
                            try:
                                return callback()
                            finally:
                                acquisition = active_lock_acquisition["value"]
                                if acquisition is not None:
                                    cache = acquisition["source_cache"]
                                    lock_events[-1]["source_cache"] = ({
                                        "source_count": len(cache["bytes"]),
                                        "source_bytes": cache["bytes_total"],
                                        "parsed_json_count": len(cache["json"]),
                                        "stored_commitment_rows": len(cache["stored_commitments"]),
                                        "uncached_source_reads": cache["uncached_source_read_count"]}
                                        if cache is not None else None)
                                    for source_event in reversed(ledger_lock_events):
                                        if (source_event.get("event") == "released"
                                                and source_event.get("thread_id")
                                                    == acquisition["thread_id"]
                                                and source_event.get("real_perf_seconds", 0)
                                                    >= acquisition["acquired_at"]):
                                            lock_events[-1]["hold_seconds"] = source_event.get(
                                                "held_seconds")
                                            lock_events[-1]["result"] = "released"
                                            break
                                    active_lock_acquisition["value"] = None
                                active_lock_operation["label"] = None

                        row = {"shape": shape, "provider": provider,
                            "fit_seconds": 0.0, "debits": []}
                        row["lock_events"] = lock_events
                        try:
                            started = time.monotonic()
                            fit = measured_call("check_stage_fit", lambda:
                                ledger.check_stage_fit(reservation_id,
                                    stage="retrieval", remaining=remaining))
                            row["fit_seconds"] = time.monotonic() - started
                            row["fit_eligible"] = fit.eligible
                            row["fit_reasons"] = list(fit.reason_codes)
                            if fit.eligible is not True:
                                return row
                            for part_index in range(2):
                                started = time.monotonic()
                                accepted = measured_call("debit_result_transfer", lambda:
                                    ledger.debit_result_transfer(reservation_id,
                                        provider=provider,
                                        attempt_id=f"mixed-{shape}-{reservation_id}-{provider}-part-{part_index}",
                                        maximum_payload_bytes=1))
                                row["debits"].append({"accepted": accepted,
                                    "elapsed_seconds": time.monotonic() - started})
                            return row
                        except BaseException as exc:
                            row["exception_type"] = type(exc).__name__
                            row["exception"] = str(exc)
                            return row

                    mixed_tasks = [(reservation_id, provider,
                        runtime_allowances[reservation_id])
                        for reservation_id in component_reservations
                        for provider in ("aws", "azure", "gcp")]
                    context = multiprocessing.get_context("fork")
                    process_results = context.Queue()
                    processes = []
                    def process_mixed_worker(selected, output):
                        with ThreadPoolExecutor(max_workers=3) as pool:
                            output.put(list(pool.map(
                                lambda task: mixed_worker(str(ledger_path_for_trace),
                                    settings["ledger"]["scope_id"], stage["controller_session_id"],
                                    task[0], task[1], task[2], "two-process"),
                                selected)))
                    for reservation_id in component_reservations:
                        process_tasks = [task for task in mixed_tasks
                            if task[0] == reservation_id]
                        proc = context.Process(target=process_mixed_worker,
                            args=(process_tasks, process_results))
                        proc.start()
                        processes.append(proc)
                    two_process_results = [process_results.get(timeout=90)
                        for _ in processes]
                    for proc in processes:
                        proc.join(timeout=90)
                        if proc.exitcode != 0:
                            raise AssertionError(f"mixed component process exited {proc.exitcode}")
                    two_process_rows = [row for batch in two_process_results for row in batch]

                    with ThreadPoolExecutor(max_workers=6) as pool:
                        one_process_rows = list(pool.map(
                            lambda task: mixed_worker(str(ledger_path_for_trace),
                                settings["ledger"]["scope_id"], stage["controller_session_id"],
                                task[0], task[1], task[2], "one-process"),
                            mixed_tasks))
                    print("ARCHIVE_DEBIT_MIXED_COMPONENT_OBSERVATIONS=" + json.dumps({
                        "two_process_2x3": two_process_rows,
                        "one_process_6": one_process_rows}, sort_keys=True))
                    for row in two_process_rows + one_process_rows:
                        if (row.get("fit_eligible") is not True
                                or len(row.get("debits", [])) != 2
                                or any(item.get("accepted") is not True for item in row["debits"])):
                            raise AssertionError("mixed stage-fit/debit component operation failed: "
                                + json.dumps(row, sort_keys=True))
                    for shape in ("two-process", "one-process"):
                        duplicate = component_ledger.debit_result_transfer(
                            component_reservations[0], provider="aws",
                            attempt_id=f"mixed-{shape}-{component_reservations[0]}-aws-part-0",
                            maximum_payload_bytes=1)
                        if duplicate is not False:
                            raise AssertionError(f"{shape} mixed component duplicate was accepted")
                    print("ARCHIVE_DEBIT_MIXED_COMPONENT=" + json.dumps({
                        "scope": "component_only_TEMP_ledger_no_provider_or_cleanup",
                        "two_process_2x3": two_process_rows,
                        "one_process_6": one_process_rows}, sort_keys=True))
                    after_mixed = component_ledger._read()
                    if any(after_mixed["reservations"].get(key)
                            != before_component["reservations"].get(key)
                            for key in original_reservations):
                        raise AssertionError("mixed debit operations changed another reservation row")
                    if (after_mixed["funding_remaining"] != before_component["funding_remaining"]
                            or after_mixed["source_history"][:len(before_component["source_history"])]
                                != before_component["source_history"]
                            or after_mixed.get("history", [])[:len(before_component.get("history", []))]
                                != before_component.get("history", [])):
                        raise AssertionError("mixed debit operations changed funding or retained source history")
                    if native_history and Path(native_history_source).read_bytes() != native_history_bytes:
                        raise AssertionError("mixed component changed the pinned native snapshot bytes")
                    print("MIXED_COMPONENT_ONLY_COMPLETE")
                    return {"component_only": True, "mixed_component_only": True}
                tasks = []
                for reservation_id in component_reservations:
                    record = before_component["reservations"][reservation_id]
                    for provider in ("aws", "azure", "gcp"):
                        if provider not in record.get("result_transfer", {}):
                            raise AssertionError("component parent lacks a provider transfer allowance")
                        for part_index in range(2):
                            tasks.append((reservation_id, provider, part_index))

                def debit_worker(path, scope_id, session_id, clock_now, worker_tasks, output):
                    from cloud_network_benchmark.admission import BudgetLedger
                    from concurrent.futures import ThreadPoolExecutor
                    ledger = BudgetLedger(Path(path), scope_id=scope_id,
                        utc_now=lambda: clock_now, monotonic_now=time.monotonic,
                        controller_session_id=session_id)
                    def debit_one(task):
                        reservation_id, provider, part_index = task
                        started = time.monotonic()
                        try:
                            accepted = ledger.debit_result_transfer(reservation_id,
                                provider=provider,
                                attempt_id=f"component-{reservation_id}-{provider}-part-{part_index}",
                                maximum_payload_bytes=1)
                            return {"provider": provider, "accepted": accepted,
                                "elapsed_seconds": time.monotonic() - started}
                        except BaseException as exc:
                            return {"provider": provider, "elapsed_seconds": time.monotonic() - started,
                                "exception_type": type(exc).__name__, "exception": str(exc)}
                    with ThreadPoolExecutor(max_workers=3) as pool:
                        output.put(list(pool.map(debit_one, worker_tasks)))

                context = multiprocessing.get_context("fork")
                result_queue = context.Queue()
                workers = []
                for process_index in range(2):
                    proc = context.Process(target=debit_worker, args=(
                        str(ledger_path_for_trace), settings["ledger"]["scope_id"],
                        activated_stage["controller_session_id"], now,
                        tasks[process_index * 6:(process_index + 1) * 6], result_queue))
                    proc.start()
                    workers.append(proc)
                component_results = [result_queue.get(timeout=90) for _ in workers]
                for proc in workers:
                    proc.join(timeout=90)
                    if proc.exitcode != 0:
                        raise AssertionError(f"component debit worker exited {proc.exitcode}")
                flat_results = [row for batch in component_results for row in batch]
                print("ARCHIVE_DEBIT_COMPONENT=" + json.dumps({
                    "scope": "component_only_TEMP_ledger_no_provider_or_cleanup",
                    "calls": flat_results}, sort_keys=True))
                if len(flat_results) != 12 or any(row.get("accepted") is not True for row in flat_results):
                    raise AssertionError("component-only concurrent debit calls did not all succeed")
                after_component = component_ledger._read()
                for reservation_id in component_reservations:
                    for provider in ("aws", "azure", "gcp"):
                        for part_index in range(2):
                            attempt_id = f"component-{reservation_id}-{provider}-part-{part_index}"
                            if (after_component["reservations"][reservation_id]["result_transfer"]
                                    [provider]["attempts"].get(attempt_id) != 1):
                                raise AssertionError("component debit was not durably recorded")
                duplicate = component_ledger.debit_result_transfer(component_reservations[0],
                    provider="aws",
                    attempt_id=f"component-{component_reservations[0]}-aws-part-0",
                    maximum_payload_bytes=1)
                if duplicate is not False:
                    raise AssertionError("component duplicate attempt was not rejected")
                if any(after_component["reservations"].get(key) != before_component["reservations"].get(key)
                        for key in original_reservations):
                    raise AssertionError("component debits changed another reservation row")
                if (after_component["funding_remaining"] != before_component["funding_remaining"]
                        or after_component["source_history"][:len(before_component["source_history"])]
                            != before_component["source_history"]
                        or after_component.get("history", [])[:len(before_component.get("history", []))]
                            != before_component.get("history", [])):
                    raise AssertionError("component debits changed funding or retained history")
                if native_history and Path(native_history_source).read_bytes() != native_history_bytes:
                    raise AssertionError("component-only run changed the pinned native snapshot bytes")
                print("COMPONENT_ONLY_COMPLETE")
                return {"component_only": True, "reservations": len(component_reservations)}

            driver.dispatch = component_dispatch
        result = driver.activate_frozen_draft(bundle_path, stage_id=stage["stage_id"],
            settings_path=settings_path, execute=True, root=repository_root,
            acceptance_plan_authority_path=machine_authority_path)
        if (os.environ.get("CNB_ARCHIVE_DEBIT_COMPONENT_ONLY") == "1"
                or os.environ.get("CNB_ARCHIVE_DEBIT_MIXED_COMPONENT_ONLY") == "1"):
            if not isinstance(result, dict) or not result.get("dispatch", {}).get("component_only"):
                raise AssertionError("component-only activation did not reach its isolated dispatch seam")
            pytest.skip("COMPONENT_ONLY_COMPLETE; no lifecycle dispatched")
    except BaseException as exc:
        activation_error = exc
    if (os.environ.get("CNB_ARCHIVE_DEBIT_COMPONENT_ONLY") == "1"
            and isinstance(activation_error, pytest.skip.Exception)):
        raise activation_error
    join_error = None
    try:
        cli_boundary.join_all(timeout=150.0)
        if len(cli_boundary.guest_archive_commands) != 12:
            raise AssertionError("joined operator chain guest archive CLI count differs from six two-VM children: "
                f"{len(cli_boundary.guest_archive_commands)}")
    except BaseException as exc:
        join_error = exc
    reviewer_join_error = None
    if not machine_plan_mode:
        try:
            reviewer.stop_and_join(timeout=150.0)
        except BaseException as exc:
            reviewer_join_error = exc
    if reviewer.errors:
        preserve_failed_stage_results("reviewer_failure")
        failures = [{"request": path, "error": repr(exc),
            "traceback": "".join(traceback.format_exception(exc))}
            for path, exc in reviewer.errors]
        raise AssertionError("actual offline review watcher failed: "
            + json.dumps(failures, sort_keys=True)) from reviewer.errors[0][1]
    if reviewer_join_error is not None:
        raise reviewer_join_error
    if activation_error is not None:
        raise activation_error
    if join_error is not None:
        raise join_error
    print("ACTUAL_COMMAND_REQUESTS=" + json.dumps([row.durable_view() for row in router.requests],
        sort_keys=True, default=str))
    print("ACTUAL_COMMAND_ROUTES=" + json.dumps([{"request": row["request"].durable_view(),
        **{key: value for key, value in row.items() if key != "request"}
        } for row in router.routed_requests], sort_keys=True, default=str))
    print("ACTUAL_PROVIDER_PRIVATE_ROOTS=" + json.dumps({provider: [str(path)
        for path in roots] for provider, roots in router.runtime_roots.items()}, sort_keys=True))
    print("ACTUAL_BOUNDARY_ERRORS=" + json.dumps(router.boundary_errors, sort_keys=True))
    print("ACTUAL_BOUNDARY_OBSERVATIONS=" + json.dumps(router.boundary_observations, sort_keys=True))
    print("ACTUAL_ORIGINAL_PLAN_DISCLOSURES=" + json.dumps(reviewer.disclosures,
        sort_keys=True, default=str))
    print("ACTUAL_CLI_PROCESS_OUTPUTS=" + json.dumps([{"pid": process.pid,
        "returncode": process.returncode, "output": process.output, "command": process.command}
        for process in cli_boundary.processes], sort_keys=True, default=str))
    if machine_plan_mode:
        lifecycle_commands = [process.command for process in cli_boundary.processes
            if "lifecycle" in process.command]
        assert len(lifecycle_commands) == 2
        assert all("--acceptance-plan-authority" in command for command in lifecycle_commands)
    print("ACTUAL_STAGE_FIT_TRACE=" + json.dumps(fit_trace, sort_keys=True, default=str))
    print("ACTUAL_TRANSFER_DEBIT_TRACE=" + json.dumps(transfer_debit_trace, sort_keys=True, default=str))
    print("ACTUAL_ARCHIVE_PUBLISH_ERRORS=" + json.dumps(archive_publish_errors, sort_keys=True))
    print("ACTUAL_RETRIEVE_STAGE_OBSERVATIONS=" + json.dumps(retrieve_stage_observations,
        sort_keys=True, default=str))
    if not isinstance(result, dict) or result.get("status") != "dispatched":
        preserve_failed_stage_results("activation_did_not_dispatch")
        raise AssertionError(f"actual activation did not dispatch: {result!r}")
    assert cli_boundary.processes, "public activation did not start the actual supervisor CLI"
    assert router.requests, "actual lifecycle CLI did not reach the command router"
    assert all(process.returncode is not None for process in cli_boundary.processes)
    assert Path(result["journal"]).is_file()
    journal = json.loads(Path(result["journal"]).read_text(encoding="utf-8"))
    expected_entries = {entry["entry_id"] for entry in stage["entries"]}
    observed_entries = journal.get("entries", {})
    if (set(observed_entries) != expected_entries
            or any(row.get("state") != "archive_pending_validation"
                for row in observed_entries.values())
            or any((row.get("result") or {}).get("cleanup_open") is not False
                for row in observed_entries.values())):
        preserve_failed_stage_results("paired_lifecycle_not_cleanup_closed")
        raise AssertionError("actual paired lifecycle did not reach cleanup-closed archive-pending state: "
            + json.dumps(journal, sort_keys=True, default=str)
            + "\nactual boundary errors: " + json.dumps(router.boundary_errors, sort_keys=True)
            + "\nactual bounded-copy observations: "
            + json.dumps(router.boundary_observations, sort_keys=True)
            + "\nactual denied transfer debits: "
            + json.dumps(transfer_debit_trace, sort_keys=True, default=str)
            + "\nactual archive publish errors: "
            + json.dumps(archive_publish_errors, sort_keys=True))
    from cloud_network_benchmark.campaign import _last_json_object
    from tests.support.reduced_archive_protocol import replay_and_reconcile_actual_capsule

    archive_sink = settings["archive_sink"]
    replayed = {}
    for entry in stage["entries"]:
        journal_entry = observed_entries[entry["entry_id"]]
        lifecycle_log = Path(journal_entry["result"]["log"])
        lifecycle_report = _last_json_object(lifecycle_log)
        capsule = lifecycle_report.get("replay_capsule")
        if (lifecycle_report.get("status") != "archive_pending_validation"
                or not isinstance(capsule, dict) or capsule.get("status") != "archive_pending_replay"
                or set(capsule.get("providers", [])) != {"aws", "azure", "gcp"}):
            raise AssertionError(f"actual lifecycle did not persist its three-provider replay capsule: {lifecycle_report}")
        capsule_file = Path(capsule["path"])
        result_roots = [stage_results / "raw" / str(run_id)
            for run_id in entry["run_ids"].values()]
        for result_root in result_roots:
            export_source = Path(repository_root) / "results" / "analysis" / "archive-replays" / result_root.name
            assert not export_source.exists()
            request.addfinalizer(lambda target=export_source:
                shutil.rmtree(target, ignore_errors=True))
        entry_staging_root = Path(archive_sink["staging_directory"]) / entry["entry_id"]
        entry_materialization_root = Path(archive_sink["restore_path"]) / entry["entry_id"]
        entry_staging_root.mkdir(mode=0o700, parents=True, exist_ok=False)
        entry_materialization_root.mkdir(mode=0o700, parents=True, exist_ok=False)
        try:
            replayed[entry["entry_id"]] = replay_and_reconcile_actual_capsule(
                capsule_path=capsule_file, expected_capsule_sha256=capsule["sha256"],
                backend=fake_gcs, bucket=archive_sink["bucket"],
                archive_staging_root=entry_staging_root,
                materialization_root=entry_materialization_root,
                repository_root=repository_root,
                maximum_part_bytes=archive_sink["maximum_staging_bytes"],
                evaluated_at=lifecycle_clock.utc_now(), campaign_driver=driver,
                state_root=Path(stage["state_root"]), stage_id=stage["stage_id"],
                entry_id=entry["entry_id"])
        except BaseException:
            evidence = tmp_path / f"replay-failure-results-{entry['entry_id']}"
            shutil.copytree(stage_results, evidence)
            hashes = {}
            for artifact in sorted(evidence.rglob("*")):
                if artifact.is_file() and not artifact.is_symlink():
                    hashes[artifact.relative_to(evidence).as_posix()] = hashlib.sha256(artifact.read_bytes()).hexdigest()
            print("ACTUAL_REPLAY_FAILURE_RESULTS=" + json.dumps({"source": str(stage_results),
                "preserved": str(evidence), "sha256_by_file": hashes}, sort_keys=True))
            raise
    final_journal = json.loads(Path(result["journal"]).read_text(encoding="utf-8"))
    if (any(row.get("state") != "complete" for row in final_journal["entries"].values())
            or any((row.get("result") or {}).get("archive_validation") != "valid"
                for row in final_journal["entries"].values())):
        raise AssertionError("production replay/reconciliation did not close both acceptance entries: "
            + json.dumps(final_journal, sort_keys=True, default=str))
    if machine_plan_mode:
        requests = list(Path(settings["state_root"]).rglob("review-request.json"))
        decisions = list(Path(settings["state_root"]).rglob(
            "machine-plan-decisions/*/*.json"))
        if requests or len(decisions) != 12:
            raise AssertionError(f"expected zero manual requests and twelve durable machine receipts; requests={requests}, receipts={len(decisions)}")
        persisted = [json.loads(path.read_bytes()) for path in decisions]
        if (any(document.get("schema_version") != 1
                or document.get("provider") != path.parent.name
                or document.get("binding_sha256") != hashlib.sha256(
                    json.dumps(document.get("binding"), sort_keys=True, indent=2).encode() + b"\n").hexdigest()
                or document.get("decision_sha256") != hashlib.sha256(
                    json.dumps(document.get("decision"), sort_keys=True, indent=2).encode() + b"\n").hexdigest()
                or document.get("decision", {}).get("decision") != "approved"
                or document.get("decision", {}).get("checked_hashes", {}).get("plan_sha256")
                    != document.get("binding", {}).get("plan_sha256")
                for path, document in zip(decisions, persisted))):
            raise AssertionError("canonical machine decisions differ from their saved plan bindings")
        if ({document["provider"] for document in persisted} != {"aws", "azure", "gcp"}
                or any(sum(document["provider"] == provider for document in persisted) != 4
                    for provider in ("aws", "azure", "gcp"))
                or any(sum(document["decision"].get("entry_id") == entry_id
                    for document in persisted) != 6 for entry_id in ("V-S1", "V-S3"))):
            raise AssertionError("durable machine decisions do not cover both entries and all six provider roots")
        return

    if o32_current_history_temp or standing_first_allocation_temp:
        final_temp_state = temp_ledger._read()
        expected_reservations = len(retained["reservations"]) + 2
        if len(final_temp_state["reservations"]) != expected_reservations:
            raise AssertionError("current-history run did not preserve its baseline rows plus exactly two new parents")
        for state_key in ("reservations", "events", "claims", "campaign_claims"):
            original_rows = retained.get(state_key, {})
            current_rows = final_temp_state.get(state_key, {})
            if any(current_rows.get(key) != value for key, value in original_rows.items()):
                raise AssertionError(f"O32 full chain changed retained {state_key}")
        for history_key in ("history", "source_history"):
            if history_key in retained:
                prefix = retained[history_key]
                if final_temp_state.get(history_key, [])[:len(prefix)] != prefix:
                    raise AssertionError(f"O32 full chain changed retained {history_key} prefix")
        original_pair_ids = {member["reservation_id"] for member in
            __import__("cloud_network_benchmark.v2_precreation_pair", fromlist=["PAIR"]).PAIR}
        if any(final_temp_state["reservations"].get(rid) != retained["reservations"].get(rid)
                for rid in original_pair_ids):
            raise AssertionError("O32 current-history run changed the earlier unused-pair cancellation rows")
        active_cost_source = final_temp_state.get("active_cost_source", {})
        if o32_current_history_temp:
            if active_cost_source.get("o32_financial_amendment") != o32_amendment_bundle:
                raise AssertionError("O32 active cost source does not retain the exact amendment bundle")
        elif active_cost_source.get("continuation_working_allocation", {}).get(
                "source_sha256") != standing_source_ref["sha256"]:
            raise AssertionError("standing active cost source does not retain the exact TEMP amendment")
        produced = [record for record in final_temp_state["reservations"].values()
            if record.get("financial", {}).get("stage_id") == stage["stage_id"]]
        if len(produced) != 2:
            raise AssertionError("O32 production activation did not reserve exactly two new parents")

    if v2_pair_reuse_temp:
        final_temp_state = temp_ledger._read()
        if final_temp_state["funding_remaining"] != original_free:
            raise AssertionError("production paired reserve changed free balances after exact v2 reuse")
        o26_id = "ac6abe2edd69d4adf312ef0910dc94f2"
        if o26_id not in retained["reservations"] or o26_id not in final_temp_state["reservations"]:
            raise AssertionError("expected O26 S1 reservation is missing from a compared TEMP ledger")
        if final_temp_state["reservations"][o26_id] != retained["reservations"][o26_id]:
            raise AssertionError("v2/DRAFT qualification changed the already-withdrawn O26 S1 row")
        from cloud_network_benchmark.v2_precreation_pair import PAIR as V2_PAIR
        v2_ids = {member["reservation_id"] for member in V2_PAIR}
        if any(final_temp_state["reservations"].get(rid) != row
                for rid, row in retained["reservations"].items() if rid not in v2_ids):
            raise AssertionError("v2/DRAFT qualification changed a preserved historical reservation")
        if any(final_temp_state["events"].get(event_id) != event
                for event_id, event in retained["events"].items()):
            raise AssertionError("v2/DRAFT qualification changed an original ledger event")
        if any(final_temp_state["claims"].get(key) != claim
                for key, claim in retained["claims"].items()):
            raise AssertionError("v2/DRAFT qualification changed an original reservation claim")
        if any(final_temp_state.get("campaign_claims", {}).get(key) != claim
                for key, claim in retained.get("campaign_claims", {}).items()):
            raise AssertionError("v2/DRAFT qualification changed an original campaign claim")
        if final_temp_state["source_history"][:len(retained["source_history"])] != retained["source_history"]:
            raise AssertionError("cost reconciliation did not preserve the original source history prefix")
        if any(final_temp_state["reservations"][member["reservation_id"]].get(
                "financial_terminal_state") != "cancelled_unused" for member in V2_PAIR):
            raise AssertionError("original v2 pair history was not preserved after DRAFT reservations")
        produced = [record for record in final_temp_state["reservations"].values()
            if record.get("financial", {}).get("stage_id") == stage["stage_id"]]
        if len(produced) != 2:
            raise AssertionError("production DRAFT activation did not reserve exactly two successor parents")

    # Reuse the real synthetic ledger state after both parent reservations to
    # prove a newly minted card cannot spend this amendment on another batch.
    financial_ledger_path = Path(settings["ledger"]["path"])
    financial_ledger_bytes = financial_ledger_path.read_bytes()
    ledger_state = json.loads(financial_ledger_bytes)
    if native_history and retry_cap_removal_path:
        active_authority_sha = hashlib.sha256(card_path.read_bytes()).hexdigest()
        authorized_record = next(row for row in ledger_state["reservations"].values()
            if row.get("financial", {}).get("authority", {}).get("sha256") == active_authority_sha
            and row.get("financial", {}).get("stage_id") == stage["stage_id"])
    else:
        authorized_record = next(row for row in ledger_state["reservations"].values()
            if row.get("financial", {}).get("financial_policy_amendment", {}).get("sha256")
                == amendment_ref["sha256"])
    if native_history:
        consumed_o2_record = next(row for row in ledger_state["reservations"].values()
            if row.get("financial", {}).get("authority", {}).get("sha256")
                == "f013ad7f437b7dde16bd3b9067f3e1307d0e4653ae602f2496600d49ddaa418f")
        second_batch_snapshot = copy.deepcopy(consumed_o2_record["financial"])
    else:
        second_batch_snapshot = copy.deepcopy(authorized_record["financial"])
    second_batch_snapshot["authority"]["sha256"] = "0" * 64
    second_batch_snapshot["stage_id"] = "SYNTHETIC-SECOND-O2-STAGE"
    second_batch_snapshot["gross_eur"] = "0"
    second_batch_snapshot["cash_eur"] = "0"
    second_batch_snapshot["providers_eur"] = dict.fromkeys(
        second_batch_snapshot["providers_eur"], "0")
    from cloud_network_benchmark.financial_controls import FinancialError, check_shared_finances
    with pytest.raises(FinancialError, match="financial_amendment_batch_consumed"):
        check_shared_finances(ledger_state, second_batch_snapshot, remaining_usd=Decimal("0"))
    assert financial_ledger_path.read_bytes() == financial_ledger_bytes

    if native_history and retry_cap_removal_path:
        # Negative only: derive the candidate shape from the production snapshot,
        # then prove a real retained predecessor with reopened cleanup blocks it.
        # Keep the genuine current typed card/stage context so history validation
        # reaches the predecessor state check rather than rejecting a forged card.
        successor_snapshot = copy.deepcopy(authorized_record["financial"])
        if not (o21_mode or o22_mode):
            successor_snapshot["authority"]["sha256"] = "f" * 64
            successor_snapshot["stage_id"] = "SYNTHETIC-O4-CLEANUP-NEGATIVE"
            successor_snapshot["gross_eur"] = successor_snapshot["cash_eur"] = "0"
            successor_snapshot["providers_eur"] = dict.fromkeys(
                successor_snapshot["providers_eur"], "0")
        predecessor_id, _predecessor = next((rid, record) for rid, record
            in ledger_state["reservations"].items()
            if record.get("financial", {}).get("continuation_authorization", {}).get("sha256")
                == financial_controls._O3_CONTINUATION_SHA256
            and record.get("financial", {}).get("stage_id") != authorized_record["financial"].get("stage_id"))
        reopened = copy.deepcopy(ledger_state)
        reopened["reservations"][predecessor_id]["cleanup_open"] = True
        reopened.setdefault("cleanup_open", []).append(predecessor_id)
        with pytest.raises(FinancialError, match="financial_continuation_predecessor_open"):
            check_shared_finances(reopened, successor_snapshot, remaining_usd=Decimal("0"))
        current_o4_rows = [(rid, record) for rid, record in ledger_state["reservations"].items()
            if record.get("financial", {}).get("authority", {}).get("sha256") == active_authority_sha
            and record.get("financial", {}).get("stage_id") == stage["stage_id"]]
        assert len(current_o4_rows) == 2, "the typed O4 card must bind both parent reservation rows"
        partially_unbound = copy.deepcopy(ledger_state)
        partially_unbound["reservations"][current_o4_rows[1][0]]["financial"].pop(
            "continuation_exposure_amendment", None)
        if o9_native_history:
            with pytest.raises(FinancialError, match="financial_ledger_invalid"):
                check_shared_finances(partially_unbound, authorized_record["financial"],
                    remaining_usd=Decimal("0"))
        else:
            with pytest.raises(FinancialError, match="financial_continuation_history_invalid"):
                check_shared_finances(partially_unbound, authorized_record["financial"],
                    remaining_usd=Decimal("0"))
        if o9_native_history:
            partially_unbound_o9 = copy.deepcopy(ledger_state)
            partially_unbound_o9["reservations"][current_o4_rows[1][0]]["financial"].pop(
                "continuation_budget_amendment", None)
            with pytest.raises(FinancialError, match="financial_ledger_invalid"):
                check_shared_finances(partially_unbound_o9, authorized_record["financial"],
                    remaining_usd=Decimal("0"))
        if o16_native_history:
            partially_unbound_o16 = copy.deepcopy(ledger_state)
            partially_unbound_o16["reservations"][current_o4_rows[1][0]]["financial"].pop(
                "continuation_ceiling_amendment", None)
            expected_error = ("financial_ledger_invalid" if (o21_mode or o22_mode)
                else "financial_continuation_history_invalid")
            with pytest.raises(FinancialError, match=expected_error):
                check_shared_finances(partially_unbound_o16, authorized_record["financial"],
                    remaining_usd=Decimal("0"))
        assert financial_ledger_path.read_bytes() == financial_ledger_bytes

    # Bind the conditional CAL prerequisite to the real closed acceptance output.
    acceptance_prepared_path = Path(stage["state_root"]) / stage["stage_id"] / "prepared-stage.json"
    assert acceptance_prepared_path.is_file() and not acceptance_prepared_path.is_symlink()
    acceptance_prepared_sha256 = hashlib.sha256(acceptance_prepared_path.read_bytes()).hexdigest()
    settings["approvals"]["paid_acceptance"] = {"confirmed": True,
        "source": str(acceptance_prepared_path), "sha256": acceptance_prepared_sha256}
    activated_stage = json.loads(acceptance_prepared_path.read_text(encoding="utf-8"))
    for key in ("f10_offline", "quota_review"):
        settings["approvals"][key] = {"confirmed": True,
            "source": activated_stage["approval_refs"][key], "fields": {}}

    # O3 continuation and O2 reserve authorities are acceptance-only; reject
    # CAL before any CAL stage or provider work and without changing the ledger.
    if native_history:
        with pytest.raises(ValueError, match="limited to normal acceptance pricing"):
            prepare_stage({"stage": "calibration"}, settings, repository_root,
                Path(settings["state_root"]), Path(settings["results_root"]), Clock(), draft=False)
    else:
        with pytest.raises(ValueError, match="O2 reserve-release authority is limited to the one normal acceptance batch"):
            prepare_stage({"stage": "calibration"}, settings, repository_root,
                Path(settings["state_root"]), Path(settings["results_root"]), Clock(), draft=False)
    assert financial_ledger_path.read_bytes() == financial_ledger_bytes

    # Separately build only a typed, nonauthorizing CAL plan under the retained
    # USD 250 limit so the production financial scope guard can reject CAL.
    cal_settings = copy.deepcopy(settings)
    cal_settings["pricing"].pop("pending_eur_reserve_release", None)
    cal_settings["pricing"].pop("continuation_authorization", None)
    cal_settings["pricing"].pop("legacy_usd_guard_correction", None)
    cal_settings["pricing"].pop("continuation_exposure_amendment", None)
    cal_settings["pricing"].pop("continuation_ceiling_amendment", None)
    cal_settings["pricing"].pop("continuation_resume_source", None)
    cal_settings["pricing"].pop("continuation_budget_amendment", None)
    cal_settings["pricing"].pop("continuation_timing_proposal", None)
    cal_settings["pricing"].pop("continuation_total_ceiling_amendment", None)
    cal_settings["pricing"].pop("continuation_working_allocation_amendment", None)
    cal_settings["pricing"]["funding"] = copy.deepcopy(synthetic_cal_funding)
    if v2_pair_reuse_temp or o32_current_history_temp or standing_first_allocation_temp:
        from cloud_network_benchmark.v2_precreation_pair import PAIR as V2_PAIR
        retained_cal_support = retained["reservations"][V2_PAIR[0]["reservation_id"]][
            "plan"]["cost_envelopes"]["aws"]["components"]["expiry_cleanup_support"]
        peer_cal_support = retained["reservations"][V2_PAIR[1]["reservation_id"]][
            "plan"]["cost_envelopes"]["aws"]["components"]["expiry_cleanup_support"]
        retained_per_region_support = Decimal(str(retained["reservations"][
            V2_PAIR[0]["reservation_id"]]["plan"]["support"]["aws"][
                "expiry_cost_allowance_per_region_usd"]))
        if (retained_cal_support != peer_cal_support
                or Decimal(str(retained_cal_support["amount_usd"])) != retained_per_region_support):
            raise AssertionError("retained pair has inconsistent AWS expiry support cost")
        # The CAL plan below is synthetic and is expected to fail the retained
        # acceptance-authority scope guard. Keep its AWS source support amount
        # consistent with the same pinned one-region O22 expiry price.
        cal_settings["pricing"]["components"]["calibration"]["aws"][
            "expiry_cleanup_support"] = copy.deepcopy(retained_cal_support)
    cal_settings["state_root"] = str(tmp_path / "calibration-private")
    cal_settings["ledger"]["path"] = str(Path(cal_settings["state_root"]) / "ledger.json")
    calibration_stage = prepare_stage({"stage": "calibration"}, cal_settings,
        repository_root, Path(cal_settings["state_root"]), Path(cal_settings["results_root"]),
        Clock(), draft=False)
    calibration_results = Path(calibration_stage["results_root"])
    request.addfinalizer(lambda: shutil.rmtree(calibration_results, ignore_errors=True))
    generated_calibration = Path(calibration_stage["entries"][0]["config_path"]).parent
    request.addfinalizer(lambda: shutil.rmtree(generated_calibration, ignore_errors=True))
    cal_entry = calibration_stage["entries"][0]
    cal_runtime = load_runtime_config(Path(cal_entry["runtime_config_path"]),
        selected_providers={"aws", "azure", "gcp"})
    cal_parent, cal_children = load_initialized_campaign(Path(cal_entry["parent_manifest_path"]),
        repository_root=repository_root, config_path=Path(cal_entry["config_path"]))
    cal_campaign, _ = resolve_campaign(Path(cal_entry["config_path"]), repository_root)
    cal_costs = load_cost_inputs(Path(cal_entry["cost_inputs_path"]))
    cal_admission, cal_plan = build_admission_request(campaign=cal_campaign,
        parent=cal_parent, children=cal_children, costs=cal_costs, runtime=cal_runtime,
        controller_session_id=calibration_stage["controller_session_id"])
    from cloud_network_benchmark.financial_controls import FinancialError, validate_paid_financial_plan
    with pytest.raises(FinancialError, match="financial_scope_mismatch"):
        validate_paid_financial_plan(cal_plan, cal_admission, scope_id=stage["scope_id"],
            now=Clock().utc_now())
    cal_evidence = cal_plan.prerequisites["paid_acceptance"]
    from tests.support.reduced_cal_gate import check_actual_calibration_acceptance_prerequisite
    cal_gate = check_actual_calibration_acceptance_prerequisite(evidence=cal_evidence,
        campaign=cal_campaign)
    assert cal_gate["accepted"] is True
    assert cal_gate["accepted_campaign_count"] == 2
    assert set(cal_gate["rejected_cases"]) >= {"missing", "pending_incomplete",
        "source_mismatch", "accepted_manifest_source_mismatch"}
    assert financial_ledger_path.read_bytes() == financial_ledger_bytes
    assert len(router.runtime_roots["aws"]) == 2
    assert len(router.runtime_roots["azure"]) == 2
    assert len(router.runtime_roots["gcp"]) == 2
    assert len({str(path) for values in router.runtime_roots.values() for path in values}) == 6
    warning_results = router.azure_recoverable_cloud_init["results"]
    assert len(warning_results) == 1
    warning_result = warning_results[0]
    warning_status = json.loads(warning_result["stdout"])
    assert warning_result["action_id"] == "f02r-vm_b-cloud-init"
    assert warning_result["outcome"] == "failed" and warning_result["exit_code"] == 2
    assert warning_status["status"] == "done" and warning_status["extended_status"] == "degraded done"
    assert warning_status["errors"] == []
    assert warning_status["recoverable_errors"] == {
        "modules-final": ["synthetic Azure VM_B recoverable warning"]}
    routed_guest_roots = {(row["provider"], row["deployment_id"], root)
        for row in router.routed_requests if row["request"].action_id.startswith("f09-guest-")
        for root in row["guest_workspace_roots"]}
    expected_guest_roots = {(provider, str(leaf.deployment.deployment_id), str(path))
        for (provider, _), leaf in router._leaves.items()
        for responder in [router._remotes[(provider, leaf.deployment.run_id,
            leaf.deployment.deployment_id)]]
        for path in responder.workspace_roots.values()}
    assert routed_guest_roots == expected_guest_roots
    terraform_requests = [row for row in router.requests if "terraform" in row.argv[0]]
    assert terraform_requests
    assert all(row.environment.get("TF_CLI_CONFIG_FILE") == str(mirror_config)
        for row in terraform_requests)
    if machine_plan_mode:
        requests = list(Path(settings["state_root"]).rglob("review-request.json"))
        decisions = list(Path(settings["state_root"]).rglob("accepted-machine-plan-decision.json"))
        if requests:
            raise AssertionError(f"machine-plan acceptance published manual review requests: {requests}")
        if len(decisions) != 12:
            raise AssertionError(f"expected 12 accepted machine plan decisions, observed {len(decisions)}")
    else:
        assert reviewer.disclosures
    if native_history:
        assert Path(native_history_source).read_bytes() == native_history_bytes
