"""Cleanup-only reconstruction from the private, source-bound F09 attempt."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
import re
import stat
from pathlib import Path
import time
from typing import Any

from pydantic import Field, model_validator

from .contracts.admission import ExpiryRequest, ReservationEvidence
from .contracts.common import Provider, StrictModel
from .contracts.deployment import ProviderDeploymentInput


class SavedProviderCleanupSettings(StrictModel):
    schema_version: int = Field(strict=True, ge=1, le=1)
    provider: Provider
    deployment: ProviderDeploymentInput
    reservation: ReservationEvidence
    expiry_request: ExpiryRequest
    provider_lead_seconds: float = Field(gt=0)
    settings: dict[str, Any]
    snapshot_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")

    @model_validator(mode="after")
    def source_and_identity(self):
        payload = self.model_dump(mode="json", exclude={"snapshot_sha256"})
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        if hashlib.sha256(raw).hexdigest() != self.snapshot_sha256:
            raise ValueError("saved provider cleanup settings digest does not match its bytes")
        if self.deployment.provider != self.provider or self.deployment.reservation.value != self.reservation:
            raise ValueError("saved provider cleanup identity differs from its reservation")
        if (self.expiry_request.provider != self.provider or self.expiry_request.run_id != self.deployment.run_id
                or self.expiry_request.deployment_id != self.deployment.deployment_id
                or self.expiry_request.reservation_id.value != self.reservation.reservation_id.value):
            raise ValueError("saved expiry request differs from its original deployment")
        return self


def save_cleanup_settings(*, provider: str, deployment: ProviderDeploymentInput,
        request: ExpiryRequest, reservation: ReservationEvidence, provider_lead_seconds: float, settings: Any,
        private_root: Path) -> Path:
    provider = Provider(provider).value
    root = Path(private_root)
    cleanup_root = root / "f09-cleanup"
    folder = cleanup_root / provider
    if any(path.is_symlink() for path in (root, cleanup_root, folder)):
        raise ValueError("private cleanup settings directory cannot be a symlink")
    for path in (root, cleanup_root, folder):
        path.mkdir(mode=0o700, parents=False, exist_ok=True)
        os.chmod(path, 0o700)
    target = folder / f"{deployment.run_id}-{deployment.deployment_id}.json"
    settings_value = settings.model_dump(mode="json") if hasattr(settings, "model_dump") else settings
    body = {"schema_version": 1, "provider": provider,
        "deployment": deployment.model_dump(mode="json"),
        "reservation": reservation.model_dump(mode="json"),
        "expiry_request": request.model_dump(mode="json"),
        "provider_lead_seconds": provider_lead_seconds, "settings": settings_value}
    raw = json.dumps(body, sort_keys=True, separators=(",", ":")).encode()
    payload = {**body, "snapshot_sha256": hashlib.sha256(raw).hexdigest()}
    serialized = (json.dumps(payload, sort_keys=True, indent=2) + "\n").encode()
    if target.exists() or target.is_symlink():
        if target.is_symlink() or target.read_bytes() != serialized:
            raise FileExistsError("saved provider cleanup settings already differ from this attempt")
        return target
    fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(serialized); stream.flush(); os.fsync(stream.fileno())
    return target


def load_cleanup_settings(path: Path) -> SavedProviderCleanupSettings:
    path = Path(path)
    if path.is_symlink() or not path.is_file() or any(parent.is_symlink() for parent in path.parents):
        raise ValueError("saved provider cleanup settings must be a regular file without symlink parents")
    if os.stat(path).st_mode & 0o077:
        raise PermissionError("saved provider cleanup settings must remain private")
    return SavedProviderCleanupSettings.model_validate_json(path.read_text(encoding="utf-8"))


class CleanupClock:
    @staticmethod
    def monotonic() -> float: return time.monotonic()
    @staticmethod
    def utc_now() -> datetime: return datetime.now(timezone.utc)


def _saved_azure_timing(record: Any, saved: SavedProviderCleanupSettings) -> tuple[str | None, str | None]:
    if saved.provider != Provider.AZURE or saved.deployment.admission.timing_profile is None:
        return None, None
    from . import azure_provider
    try:
        raw_path = saved.settings.get("cleanup_timing_path")
        if not isinstance(raw_path, str) or not raw_path:
            raise ValueError("profile timing-state path is missing")
        path = Path(raw_path)
        if path.is_symlink() or not path.is_file() or any(parent.is_symlink() for parent in path.parents):
            raise ValueError("profile timing state is missing or unsafe")
        if path.stat().st_mode & 0o077:
            raise PermissionError("profile timing state is not private")
        state = json.loads(path.read_text(encoding="utf-8"))
        if (not isinstance(state, dict) or state.get("sha256") != azure_provider._profile_timing_digest(state)
                or state.get("run_id") != saved.deployment.run_id
                or state.get("deployment_id") != saved.deployment.deployment_id
                or state.get("reservation_id") != saved.reservation.reservation_id.value
                or state.get("config_sha256") != saved.deployment.config_sha256):
            raise ValueError("profile timing state is corrupt or belongs to another attempt")
        if state.get("clock_identity") != azure_provider._clock_identity():
            return "unknown", "cleanup resumed on a different monotonic clock epoch"
        if (time.monotonic() < float(state.get("last_monotonic", 0))
                or datetime.now(timezone.utc) < datetime.fromisoformat(state.get("last_utc", "1970-01-01T00:00:00+00:00"))):
            return "unknown", "cleanup clock moved backwards since its last durable observation"
        status = state.get("timing_status")
        if status not in {"within_deadline", "late", "unknown"}:
            return "unknown", "profile timing status is missing or unsupported"
        failure = state.get("timing_failure")
        if record.cleanup_timing_status in {"late", "unknown"}:
            status = record.cleanup_timing_status
            failure = failure or record.cleanup_timing_failure
        return status, failure
    except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError) as exc:
        return "unknown", f"profile timing state is unavailable ({type(exc).__name__})"


def _expected_journal(saved: SavedProviderCleanupSettings) -> Path:
    deployment = saved.deployment
    if saved.provider == Provider.AWS:
        from .providers import aws
        settings = __import__("cloud_network_benchmark.providers.aws", fromlist=["AwsRuntimeSettings"]).AwsRuntimeSettings.model_validate(saved.settings)
        return settings.private_state_root / saved.expiry_request.resource_namespace / deployment.run_id / deployment.deployment_id / "attempt.json"
    if saved.provider == Provider.GCP:
        settings = __import__("cloud_network_benchmark.providers.gcp", fromlist=["GcpRuntimeSettings"]).GcpRuntimeSettings.model_validate(saved.settings)
        prefix = hashlib.sha256(deployment.run_id.encode()).hexdigest()[:12]
        return settings.private_state_root / prefix / deployment.run_id / deployment.deployment_id / "attempt.json"
    from .azure_provider import AzureRuntimeOptions
    options = AzureRuntimeOptions.model_validate(saved.settings)
    return options.attempt_root / "recovery.json"


def _gcp_cleanup_inventory_commands_valid(commands: Any, settings: Any) -> bool:
    """Accept only repeated, successful read-only inventory polls for this project."""
    import re
    from .contracts.execution import CommandRequest, CommandResult
    from .providers.gcp import GCP_CLEANUP_INVENTORY_COMMANDS

    actions = [action for action, _ in GCP_CLEANUP_INVENTORY_COMMANDS]
    if not isinstance(commands, list):
        return False
    observed: list[str] = []
    request_keys = {"action_id", "action_type", "argv", "cwd", "environment_classification",
        "acquisition_invocation_id", "timeout_seconds", "environment_keys", "stdin_supplied"}
    result_keys = {"action_id", "outcome", "started_at", "finished_at", "duration_seconds",
        "duration_basis", "monotonic_started", "monotonic_finished", "utc_elapsed_discrepancy_seconds",
        "exit_code", "stdout", "stderr", "redactions_applied"}
    command_args = dict(GCP_CLEANUP_INVENTORY_COMMANDS)
    for event in commands:
        if not isinstance(event, dict) or set(event) != {"request", "result"}:
            return False
        request_view, result_view = event["request"], event["result"]
        if not isinstance(request_view, dict) or set(request_view) != request_keys:
            return False
        if not isinstance(result_view, dict) or set(result_view) != result_keys:
            return False
        action_id = request_view.get("action_id")
        if action_id not in command_args:
            return False
        expected_argv = [settings.gcloud, *command_args[action_id], "--project", settings.project_id, "--format=json"]
        if (request_view.get("action_type") != "gcp_provider_control"
                or request_view.get("argv") != expected_argv
                or request_view.get("cwd") != str(settings.private_state_root)
                or request_view.get("stdin_supplied") is not False
                or not isinstance(request_view.get("environment_keys"), list)
                or any(not isinstance(key, str) for key in request_view["environment_keys"])):
            return False
        request_payload = dict(request_view)
        request_payload.pop("environment_keys")
        request_payload.pop("stdin_supplied")
        try:
            CommandRequest.model_validate(request_payload)
        except (TypeError, ValueError):
            return False
        if result_view.get("redactions_applied") is not False:
            return False
        if any(not isinstance(result_view.get(field), str)
                or re.fullmatch(r"\[omitted sha256=[a-f0-9]{64} bytes=[0-9]+\]", result_view[field]) is None
                for field in ("stdout", "stderr")):
            return False
        result_payload = dict(result_view)
        result_payload.pop("redactions_applied")
        try:
            result = CommandResult.model_validate(result_payload)
        except (TypeError, ValueError):
            return False
        if (result.action_id != action_id or getattr(result.outcome, "value", result.outcome) != "succeeded"
                or result.exit_code != 0):
            return False
        observed.append(action_id)
    # A supervisor can stop during an earlier poll; the recovered cleanup must
    # still contain at least two full, ordered all-scope polls after any prefix.
    for prefix_len in range(len(actions)):
        tail = observed[prefix_len:]
        if (observed[:prefix_len] == actions[:prefix_len] and len(tail) >= 2*len(actions)
                and len(tail) % len(actions) == 0
                and all(tail[index:index+len(actions)] == actions
                    for index in range(0, len(tail), len(actions)))):
            return True
    return False


def _validate_request(saved: SavedProviderCleanupSettings) -> None:
    d, r, reservation = saved.deployment, saved.expiry_request, saved.reservation
    from datetime import timedelta
    from .validation_profiles import provider_lead_seconds
    defaults = {Provider.AWS: 360, Provider.AZURE: 120, Provider.GCP: 30}
    expected_lead = provider_lead_seconds(d.admission.workflow_profile,
        str(saved.provider.value if hasattr(saved.provider, "value") else saved.provider), defaults[saved.provider])
    if r.expires_at.value != reservation.expires_at.value - timedelta(seconds=saved.provider_lead_seconds):
        raise ValueError("saved provider expiry request no longer matches its original F11 lead")
    # A named workflow profile fixes its provider lead. Unprofiled workflows
    # retain the exact source-bound lead saved with their original expiry
    # request; _validate_request above verifies that request against the same
    # reservation without silently substituting a profile default.
    if d.admission.workflow_profile is not None and saved.provider_lead_seconds != expected_lead:
        raise ValueError("saved provider expiry lead differs from the fixed workflow profile")
    if saved.provider == Provider.AWS:
        from .providers.aws import AwsProviderDriver, AwsRuntimeSettings
        settings = AwsRuntimeSettings.model_validate(saved.settings)
        driver = AwsProviderDriver.__new__(AwsProviderDriver); driver.settings = settings
        from .providers.aws import _namespace, _legacy_namespace
        expected_namespaces = {_namespace(d), _legacy_namespace(d)}
        expected_target = driver._target_selector(d, driver._regions(d))
        expected_action = "stop"
        from .contracts.common import Provider as P
        if (r.resource_namespace not in expected_namespaces or r.target_selector != expected_target
                or r.action != expected_action or r.expires_at.value != reservation.expires_at.value - timedelta(seconds=expected_lead)):
            raise ValueError("saved AWS request target differs from the original deployment")
    elif saved.provider == Provider.GCP:
        from .providers.gcp import GcpRuntimeSettings
        settings = GcpRuntimeSettings.model_validate(saved.settings)
        expected = f"project={settings.project_id};run_id={d.run_id};deployment_id={d.deployment_id};roles=vm_a,vm_b"
        if (r.resource_namespace != d.run_id or r.target_selector != expected or r.action != "stop"
                or r.expires_at.value != reservation.expires_at.value - timedelta(seconds=expected_lead)):
            raise ValueError("saved GCP request target differs from the original deployment")
    else:
        from . import azure_provider
        from .azure_provider import AzureRuntimeOptions
        options = AzureRuntimeOptions.model_validate(saved.settings)
        name = azure_provider._slug(d)
        ids = [f"/subscriptions/{options.subscription_id}/resourceGroups/{name}/providers/Microsoft.Compute/virtualMachines/{name}-{role}" for role in ("a", "b")]
        if r.resource_namespace != name or r.target_selector != ";".join(ids) or r.action != "deallocate":
            raise ValueError("saved Azure request target differs from the original deployment")


def cleanup_saved_provider(record: Any, *, runner: Any, utc_now=None, monotonic_now=None) -> tuple[Any, SavedProviderCleanupSettings, list[str]]:
    if not record.cleanup_settings_reference:
        raise ValueError("saved recovery record has no original provider settings reference")
    saved = load_cleanup_settings(Path(record.cleanup_settings_reference))
    if (record.provider != str(saved.provider) or record.deployment_id != saved.deployment.deployment_id
            or _expected_journal(saved).resolve() != Path(record.journal_reference).resolve()):
        raise ValueError("saved provider settings do not match the exact recovery journal reference")
    _validate_request(saved)
    d = saved.deployment
    clock = CleanupClock()
    utc_now = utc_now or clock.utc_now
    monotonic_now = monotonic_now or clock.monotonic
    if saved.provider == Provider.AWS:
        if not Path(record.journal_reference).is_file() or Path(record.journal_reference).is_symlink():
            raise ValueError("original AWS recovery journal is unavailable")
        from .providers.aws import AwsProviderDriver, AwsRuntimeSettings
        result = AwsProviderDriver(runner, AwsRuntimeSettings.model_validate(saved.settings),
            clock=utc_now).cleanup(d)
        journal = Path(record.journal_reference)
        absent_ids = _known_resource_ids(journal)
        try:
            absent_ids.extend(_nested_resource_ids(json.loads(journal.read_text()).get("safety", {})))
        except (OSError, json.JSONDecodeError):
            pass
    elif saved.provider == Provider.GCP:
        from .providers.gcp import GcpProviderDriver, GcpRuntimeSettings
        result = GcpProviderDriver(runner, GcpRuntimeSettings.model_validate(saved.settings),
            clock=utc_now).cleanup(d)
        journal = Path(record.journal_reference)
        absent_ids = _journal_ids(journal, "observed_resources") + _journal_ids(journal, "observed_disks")
        try:
            state = json.loads(journal.read_text())
            absent_ids.extend(_nested_resource_ids(state.get("templates", {})))
            absent_ids.extend(_nested_resource_ids(state.get("observed_resources", {})))
            absent_ids.extend(_nested_resource_ids(state.get("observed_disks", [])))
        except (OSError, json.JSONDecodeError):
            pass
    else:
        from . import azure_provider
        from .azure_provider import AzureRuntimeOptions
        options = AzureRuntimeOptions.model_validate(saved.settings)
        try:
            state = json.loads(Path(record.journal_reference).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            state = {}
        absent_ids = [value for value in state.get("vm_ids", ()) if isinstance(value, str)]
        prereq = state.get("expiry", {})
        absent_ids.extend(value for key, value in prereq.items()
            if key.endswith("_id") and isinstance(value, str) and value.startswith("/subscriptions/"))
        result = azure_provider.recover_shared_watcher_group_only(d, options, runner,
            options.attempt_root, clock=monotonic_now, utc_now=utc_now)
        if result is None:
            result = azure_provider.destroy(d, options, runner, clock=monotonic_now, utc_now=utc_now)
    return result, saved, list(dict.fromkeys(item for item in absent_ids if isinstance(item, str) and item.strip()))


def _nested_resource_ids(value: Any) -> list[str]:
    rows = []
    if isinstance(value, dict):
        for key, item in value.items():
            if key in {"id", "resource_id", "instance_id", "volume_id", "network_interface_id", "arn", "self_link_unique"} and isinstance(item, str) and item.strip():
                rows.append(item)
            else:
                rows.extend(_nested_resource_ids(item))
    elif isinstance(value, (list, tuple)):
        for item in value: rows.extend(_nested_resource_ids(item))
    return rows


def _journal_ids(path: Path, key: str) -> list[str]:
    try:
        value = json.loads(path.read_text(encoding="utf-8")).get(key, {})
    except (OSError, json.JSONDecodeError):
        return []
    return _nested_resource_ids(value)


def _known_resource_ids(path: Path) -> list[str]:
    """Read only the provider journal's explicit category/region ID arrays."""
    try:
        categories = json.loads(path.read_text(encoding="utf-8")).get("known_resource_ids", {})
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return []
    values = []
    if isinstance(categories, dict):
        for regions in categories.values():
            if isinstance(regions, dict):
                for ids in regions.values():
                    if isinstance(ids, list):
                        values.extend(item for item in ids if isinstance(item, str) and item.strip())
    return list(dict.fromkeys(values))


def _private_receipt(path: Path, value: dict[str, Any]) -> tuple[Path, bytes]:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.parent.is_symlink() or path.is_symlink():
        raise ValueError("cleanup receipt path cannot contain symlinks")
    raw = (json.dumps(value, sort_keys=True, indent=2) + "\n").encode()
    if path.exists():
        if path.read_bytes() != raw:
            raise FileExistsError("cleanup reconciliation receipt is immutable")
        return path, raw
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(raw); stream.flush(); os.fsync(stream.fileno())
    try:
        os.link(temporary, path)
    except FileExistsError:
        if path.read_bytes() != raw:
            raise
    finally:
        temporary.unlink(missing_ok=True)
    directory_fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)
    return path, raw


def _gcp_precreation_selector(record: Any, saved: SavedProviderCleanupSettings,
                              recovery: Any, result: Any, state: dict[str, Any]) -> str | None:
    """Bind an empty GCP inventory to one original, uncreated saved attempt."""
    from .contracts.common import CleanupState
    from .providers.gcp import GcpCleanupResult, GcpRuntimeSettings

    if (saved.provider != Provider.GCP or record.provider != "gcp"
            or record.expiry_registered is not False
            or record.creation_may_have_started is not False
            or recovery.attempt_id != saved.deployment.campaign_id
            or recovery.reservation_id != saved.reservation.reservation_id.value
            or record.deployment_id != saved.deployment.deployment_id):
        return None
    journal = Path(record.journal_reference)
    expected_journal = _expected_journal(saved)
    if (not isinstance(state, dict) or journal.is_symlink() or not journal.is_file()
            or any(parent.is_symlink() for parent in journal.parents)
            or journal.resolve() != expected_journal.resolve()):
        return None
    try:
        _validate_request(saved)
    except (TypeError, ValueError):
        return None
    settings = GcpRuntimeSettings.model_validate(saved.settings)
    from .providers.gcp import GcpProviderDriver
    binding_driver = GcpProviderDriver.__new__(GcpProviderDriver)
    binding_driver.settings = settings
    expected_binding = binding_driver._binding_fingerprint(saved.deployment)
    expected_selector = (f"project={settings.project_id};run_id={saved.deployment.run_id};"
        f"deployment_id={saved.deployment.deployment_id};roles=vm_a,vm_b")
    if (saved.expiry_request.resource_namespace != saved.deployment.run_id
            or saved.expiry_request.target_selector != expected_selector
            or state.get("run_id") != saved.deployment.run_id
            or state.get("deployment_id") != saved.deployment.deployment_id):
        return None
    bound_state = "binding_sha256" in state or "reservation_id" in state
    if bound_state:
        if (state.get("binding_sha256") != expected_binding
                or state.get("reservation_id") != recovery.reservation_id
                or ("creation_may_have_started" in state and state.get("creation_may_have_started") is not False)
                or state.get("deployment_output") is not None
                or ("registered" in state and state.get("registered") is not False)
                or state.get("expiry") is not None
                or state.get("cleanup_state") != "succeeded"
                or state.get("launch_blocked") is not False):
            return None
    else:
        # A supervisor can stop before the provider creates its journal. The
        # ordinary cleanup path then creates a minimal journal containing only
        # deployment identity and its completed empty inventory. Accept that
        # shape only when it exactly matches the returned cleanup result; any
        # added or partial identity fields must use the fully bound path above.
        allowed = {"run_id", "deployment_id", "commands", "cleanup_state", "launch_blocked",
            "inventory", "cleanup_started_at", "cleanup_absence_started_at",
            "cleanup_acceptance_timing"}
        required = {"run_id", "deployment_id", "commands", "cleanup_state", "launch_blocked", "inventory"}
        if (not required.issubset(state) or not set(state).issubset(allowed)
                or not _gcp_cleanup_inventory_commands_valid(state.get("commands"), settings)
                or state.get("cleanup_state") != "succeeded"
                or state.get("launch_blocked") is not False
                or state.get("inventory") != getattr(getattr(result, "inventory", None), "value", None)):
            return None
        for key in ("cleanup_started_at", "cleanup_absence_started_at"):
            if key in state:
                try:
                    value = datetime.fromisoformat(str(state[key]).replace("Z", "+00:00"))
                except (TypeError, ValueError):
                    return None
                if value.tzinfo is None or value.utcoffset() is None:
                    return None
        timing = state.get("cleanup_acceptance_timing")
        if timing is not None and (not isinstance(timing, dict)
                or set(timing) != {"routine_deadline_utc", "status"}
                or timing.get("status") not in {"within_deadline", "late", "unknown"}):
            return None
    registration_started = state.get("registration_may_have_started")
    if registration_started is not None and registration_started is not False and registration_started is not True:
        return None
    if registration_started is True and (
            state.get("unused_protection_destroy_attempted") is not True
            or state.get("protection_cleanup_state") != "succeeded"):
        return None
    for key in ("templates", "observed_resources", "observed_disks"):
        value = state.get(key, {} if key != "observed_disks" else [])
        if value not in ({}, []):
            return None
    if not isinstance(result, GcpCleanupResult) or (
            result.cleanup_state != CleanupState.SUCCEEDED or result.cleanup_failure is not None
            or result.primary_failure is not None
            or result.expiry.value is not None
            or result.expiry.unavailable_reason != "no native expiry was registered"):
        return None
    inventory = result.inventory.value if result.inventory else None
    if not isinstance(inventory, dict):
        return None
    region = saved.deployment.vm_a.region
    required_scopes = {"all_project_zones", region, "global"}
    completed_scopes = inventory.get("completed_scopes")
    if (not isinstance(completed_scopes, list)
            or any(not isinstance(scope, str) or not scope.strip() for scope in completed_scopes)
            or inventory.get("pages_complete") is not True
            or set(completed_scopes) != required_scopes
            or inventory.get("zone_scope") != "all_project_zones"
            or inventory.get("regions_scanned") != [region]
            or inventory.get("resources") != []
            or any(inventory.get(name) != [] for name in
                ("instances", "disks", "addresses", "support_resources"))):
        return None
    return expected_selector


def _result_is_absent(provider: Provider, result: Any, absent_ids: list[str], *,
                      gcp_precreation_selector: str | None = None,
                      azure_saved: SavedProviderCleanupSettings | None = None) -> bool:
    from .contracts.common import CleanupState
    state = getattr(result, "cleanup_state", None)
    if state not in {CleanupState.SUCCEEDED, CleanupState.NOT_REQUIRED}:
        return False
    if provider == Provider.AWS:
        if not absent_ids:
            return False
        inventory = result.inventory.value if result.inventory else None
        if not isinstance(inventory, dict) or inventory.get("complete") is not True:
            return False
        regions, safety = inventory.get("regions"), inventory.get("safety_absent")
        return (isinstance(regions, dict) and bool(regions)
            and all(row.get("complete") is True and not row.get("remaining") for row in regions.values())
            and isinstance(safety, dict) and bool(safety) and all(value is True for value in safety.values()))
    if provider == Provider.GCP:
        if not absent_ids and not gcp_precreation_selector:
            return False
        inventory = result.inventory.value if result.inventory else None
        return (isinstance(inventory, dict) and inventory.get("pages_complete") is True
            and not inventory.get("resources")
            and all(not inventory.get(name) for name in ("instances", "disks", "addresses", "support_resources")))
    # Azure's typed cleanup retains the pre-expiry Terraform inventory in
    # `resources`; the owned Automation account is expected there before the
    # expiry resources are destroyed and its exact absence is checked. Treat
    # that trace as compatible with absence only when its ID was recorded in
    # the saved recovery journal. Unexpected resource identities remain a
    # cleanup blocker.
    if (result.cleanup_state != CleanupState.SUCCEEDED or result.launch_blocked is not False
            or not isinstance(result.failures, list) or result.failures
            or not isinstance(result.resources, list)):
        return False
    allowed_automation_resources = None
    if azure_saved is not None:
        allowed_automation_resources = _azure_owned_expiry_resource_ids(azure_saved, result)
        if allowed_automation_resources is None:
            return False
    for item in result.resources:
        if not isinstance(item, dict) or item.get("id") not in absent_ids:
            return False
        if item.get("type") == "Microsoft.Automation/automationAccounts":
            continue
        # Older Azure cleanup results retain the exact pre-teardown Automation
        # runbook in their inventory. The strict driver only returns success
        # after deleting that child and proving its owned account absent. When
        # replaying saved results, admit only the name derived from this exact
        # deployment and its exact owned account parent.
        if (allowed_automation_resources is None
                or item.get("type") != "Microsoft.Automation/automationAccounts/runbooks"
                or item.get("id") not in allowed_automation_resources):
            return False
    return True


def _azure_owned_expiry_resource_ids(saved: SavedProviderCleanupSettings,
                                     result: Any) -> list[str] | None:
    """Return exact saved-deployment Automation inventory IDs, or reject it."""
    if (saved.provider != Provider.AZURE or not isinstance(result.resources, list)
            or getattr(getattr(result, "identity", None), "run_id", None) != saved.deployment.run_id
            or getattr(getattr(result, "identity", None), "deployment_id", None) != saved.deployment.deployment_id
            or getattr(getattr(result, "identity", None), "provider", None) != saved.provider):
        return None
    from . import azure_provider
    from .azure_provider import AzureRuntimeOptions
    try:
        options = AzureRuntimeOptions.model_validate(saved.settings)
        name = azure_provider._slug(saved.deployment)
    except (TypeError, ValueError):
        return None
    account = (f"/subscriptions/{options.subscription_id}/resourceGroups/{name}"
        f"/providers/Microsoft.Automation/automationAccounts/{name}-auto")
    runbook = f"{account}/runbooks/{name}-deallocate"
    expected = {
        account.lower(): "Microsoft.Automation/automationAccounts",
        runbook.lower(): "Microsoft.Automation/automationAccounts/runbooks",
    }
    observed: list[str] = []
    for item in result.resources:
        if (not isinstance(item, dict) or not isinstance(item.get("id"), str)
                or item.get("id", "").lower() not in expected
                or item.get("type") != expected[item["id"].lower()]
                or item.get("state") != "present"
                or not isinstance(item.get("source"), str) or not item["source"].strip()
                or not isinstance(item.get("observed_at"), str)):
            return None
        try:
            observed_at = datetime.fromisoformat(item["observed_at"].replace("Z", "+00:00"))
        except ValueError:
            return None
        if observed_at.tzinfo is None or observed_at.utcoffset() is None:
            return None
        observed.append(item["id"])
    if len({item.lower() for item in observed}) != len(observed):
        return None
    return observed


def reconcile_saved_cleanup_result(record: Any, result: Any, *, recovery: Any,
                                   ledger: Any, utc_now,
                                   provider_resource_ids: list[str] | None = None) -> dict[str, Any]:
    """Persist and construct the same source-bound F11 receipt for either cleanup path.

    This helper does not mutate the F11 ledger or clear recovery flags. Callers
    must durably reconcile its event first, then clear the corresponding
    recovery liability.
    """
    from .admission import Reconciliation

    if not record.cleanup_settings_reference:
        raise ValueError("cleanup receipt cannot be associated with saved settings")
    saved = load_cleanup_settings(Path(record.cleanup_settings_reference))
    if (record.provider != str(saved.provider) or record.deployment_id != saved.deployment.deployment_id
            or saved.reservation.reservation_id.value != recovery.reservation_id):
        raise ValueError("cleanup receipt identity differs from the saved attempt")
    if not recovery.ledger_path or not recovery.ledger_scope_id or not recovery.reservation_id:
        raise ValueError("saved attempt lacks its original F11 ledger reference")
    if (Path(ledger.path).resolve() != Path(recovery.ledger_path).resolve()
            or ledger.scope_id != recovery.ledger_scope_id):
        raise ValueError("cleanup reconciliation did not use the original F11 ledger")
    try:
        reservation = ledger.inspect()["reservations"][recovery.reservation_id]
        expected = ReservationEvidence.model_validate(reservation["evidence"])
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("original F11 reservation evidence is unavailable") from exc
    if saved.reservation.model_dump(mode="json") != expected.model_dump(mode="json"):
        raise ValueError("saved provider cleanup reservation differs from original F11 evidence")

    journal = Path(record.journal_reference)
    try:
        state = json.loads(journal.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        state = {}
    gcp_precreation_selector = None
    if provider_resource_ids is not None:
        if (not isinstance(provider_resource_ids, list)
                or any(not isinstance(item, str) or not item.strip() for item in provider_resource_ids)):
            raise ValueError("provider cleanup resource identities are malformed")
        absent_ids = list(dict.fromkeys(provider_resource_ids))
    elif saved.provider == Provider.AWS:
        absent_ids = _known_resource_ids(journal) + _nested_resource_ids(state.get("safety", {}))
    elif saved.provider == Provider.GCP:
        absent_ids = (_journal_ids(journal, "observed_resources") + _journal_ids(journal, "observed_disks")
            + _nested_resource_ids(state.get("templates", {}))
            + _nested_resource_ids(state.get("observed_resources", {}))
            + _nested_resource_ids(state.get("observed_disks", [])))
    else:
        absent_ids = [value for value in state.get("vm_ids", ()) if isinstance(value, str)]
        prereq = state.get("expiry", {})
        absent_ids.extend(value for key, value in prereq.items()
            if key.endswith("_id") and isinstance(value, str) and value.startswith("/subscriptions/"))
        if not absent_ids:
            # Azure removes its private provider journal only after every direct
            # VM/Automation absence check, resource inventory, and RBAC inventory
            # succeeds. `_validate_request` above binds these IDs to that attempt.
            absent_ids = [item for item in saved.expiry_request.target_selector.split(";") if item]
        if result is not None:
            owned_expiry_ids = _azure_owned_expiry_resource_ids(saved, result)
            if owned_expiry_ids is not None:
                absent_ids.extend(owned_expiry_ids)
    if saved.provider == Provider.AZURE:
        identity = getattr(result, "identity", None)
        if (identity is None or identity.run_id != saved.deployment.run_id
                or identity.deployment_id != saved.deployment.deployment_id
                or getattr(identity.provider, "value", identity.provider) != str(saved.provider)):
            raise ValueError("Azure cleanup result identity differs from the saved deployment")
    gcp_identity_mismatch = False
    if saved.provider == Provider.GCP:
        journal_ids = (_journal_ids(journal, "observed_resources") + _journal_ids(journal, "observed_disks")
            + _nested_resource_ids(state.get("templates", {}))
            + _nested_resource_ids(state.get("observed_resources", {}))
            + _nested_resource_ids(state.get("observed_disks", [])))
        journal_ids = list(dict.fromkeys(item for item in journal_ids if isinstance(item, str) and item.strip()))
        if absent_ids:
            gcp_identity_mismatch = set(absent_ids) != set(journal_ids)
        elif result is not None:
            gcp_precreation_selector = _gcp_precreation_selector(record, saved, recovery, result, state)
            if gcp_precreation_selector:
                absent_ids = [gcp_precreation_selector]
    if saved.provider == Provider.AWS and result is not None:
        inventory = getattr(getattr(result,"inventory",None),"value",None)
        if isinstance(inventory,dict):
            absent_ids.extend(_nested_resource_ids(inventory.get("safety_targets",{})))
    absent_ids = list(dict.fromkeys(item for item in absent_ids if isinstance(item, str) and item.strip()))
    verified_absent = result is not None and not gcp_identity_mismatch and _result_is_absent(saved.provider, result, absent_ids,
        gcp_precreation_selector=(gcp_precreation_selector if saved.provider == Provider.GCP else None),
        azure_saved=(saved if saved.provider == Provider.AZURE else None))
    at = utc_now()
    typed = result.model_dump(mode="json") if result is not None and hasattr(result, "model_dump") else None
    receipt = {"schema_version": 1, "provider": str(saved.provider),
        "reservation_id": recovery.reservation_id, "deployment_id": saved.deployment.deployment_id,
        "occurred_at": at.isoformat(), "cleanup_result": typed,
        "absence_proved": verified_absent,
        "absence_identity_kind": ("source_bound_selector" if gcp_precreation_selector else "provider_resource_ids"),
        "absent_resource_ids": sorted(set(absent_ids)) if verified_absent else []}
    raw = (json.dumps(receipt, sort_keys=True, indent=2) + "\n").encode()
    digest = hashlib.sha256(raw).hexdigest()
    receipt_path = Path(record.cleanup_settings_reference).with_name(
        f"{recovery.reservation_id}-{record.provider}-cleanup-{digest[:16]}.json")
    receipt_path, _ = _private_receipt(receipt_path, receipt)
    failure = None
    if not verified_absent:
        cleanup_fail = getattr(result, "cleanup_failure", None) if result is not None else None
        if cleanup_fail is not None:
            failure = {"category": cleanup_fail.category, "message": cleanup_fail.message[:500]}
        else:
            failure = {"category": "cleanup_incomplete", "message": "provider absence is not proved"}
    event = Reconciliation(event_id=f"cleanup-{recovery.reservation_id}-{record.provider}-{digest[:16]}",
        reservation_id=recovery.reservation_id, provider=record.provider,
        source_sha256=digest, source_path=str(receipt_path), incurred_usd=None,
        actual=False, cleanup_verified_absent=verified_absent,
        billable_resources_present=False if verified_absent else None,
        cleanup_status_reported=True, failure=failure, occurred_at=at,
        billing_final=False, billing_amount_kind="cumulative",
        absence_evidence_id=(f"{record.provider}-cleanup-{digest[:16]}" if verified_absent else None),
        absent_resource_ids=tuple(sorted(set(absent_ids))) if verified_absent else ())
    return {"ledger_event": event, "absence_proved": verified_absent,
        "billable_resources_present": False if verified_absent else None,
        "cleanup_open": not verified_absent, "billing_final": False, "incurred_usd": None}


def replay_saved_cleanup_receipt(record: Any, *, recovery: Any, ledger: Any,
                                recovery_path: Path | None = None) -> bool:
    """Verify a durable cleanup receipt and idempotently reconcile its exact event."""
    from .admission import Reconciliation

    if not record.cleanup_settings_reference or not recovery.reservation_id:
        return False
    settings_path = Path(record.cleanup_settings_reference)
    if not settings_path.is_file() or settings_path.is_symlink():
        if recovery_path is None:
            return False
        from .precreation_cleanup import replay_precreation_absence_receipt
        return replay_precreation_absence_receipt(record, recovery=recovery,
            ledger=ledger, recovery_path=Path(recovery_path))
    directory = settings_path.parent
    saved = load_cleanup_settings(settings_path)
    if (str(saved.provider) != record.provider or saved.deployment.deployment_id != record.deployment_id
            or saved.reservation.reservation_id.value != recovery.reservation_id):
        return False
    if (Path(ledger.path).resolve() != Path(recovery.ledger_path).resolve()
            or ledger.scope_id != recovery.ledger_scope_id):
        return False
    if saved.provider == Provider.AZURE:
        auxiliary_spec = saved.settings.get("azure_auxiliary_cleanup")
        if isinstance(auxiliary_spec, dict):
            from .azure_provider import (find_unknown_shared_group_absence_reconciliation,
                validate_unknown_shared_group_absence_reconciliation)
            shared_receipt_path = find_unknown_shared_group_absence_reconciliation(auxiliary_spec)
            if shared_receipt_path is not None:
                receipt = validate_unknown_shared_group_absence_reconciliation(
                    auxiliary_spec, shared_receipt_path)
                owner = next((item for item in auxiliary_spec["owners"]
                    if item.get("deployment_id") == saved.deployment.deployment_id
                    and item.get("run_id") == saved.deployment.run_id
                    and item.get("config_sha256") == saved.deployment.config_sha256), None)
                if owner is None or receipt["spec_sha256"] != hashlib.sha256(json.dumps(
                        {key: value for key, value in auxiliary_spec.items() if key != "state_root"},
                        sort_keys=True, separators=(",", ":")).encode()).hexdigest():
                    raise ValueError("Azure shared reconciliation does not bind this exact saved owner")
                expected_vm_ids = set(owner["vm_ids"])
                selected_vm_ids = set(saved.expiry_request.target_selector.split(";"))
                if not expected_vm_ids or selected_vm_ids != expected_vm_ids:
                    raise ValueError("Azure shared reconciliation owner differs from its original expiry selector")
                digest = hashlib.sha256(shared_receipt_path.read_bytes()).hexdigest()
                event = Reconciliation(event_id=(f"cleanup-{recovery.reservation_id}-azure-{digest[:16]}"),
                    reservation_id=recovery.reservation_id, provider=record.provider,
                    source_sha256=digest, incurred_usd=None, actual=False,
                    cleanup_verified_absent=True, billable_resources_present=False,
                    cleanup_status_reported=True, failure=None,
                    occurred_at=datetime.fromisoformat(receipt["reconciled_at_utc"]),
                    billing_final=False, billing_amount_kind="cumulative",
                    released_funding_by_bucket={}, source_path=str(shared_receipt_path),
                    absence_evidence_id=f"azure-shared-absence-{digest[:16]}",
                    absent_resource_ids=tuple(sorted(expected_vm_ids | set(owner["nic_ids"])
                        | {owner["resource_group_id"], auxiliary_spec["resource_group_id"],
                            auxiliary_spec["watcher_id"]})))
                try:
                    ledger.reconcile(event)
                except BaseException as exc:
                    raise RuntimeError("original F11 Azure shared-cleanup receipt reconciliation failed") from exc
                return ledger.inspect().get("reservations", {}).get(recovery.reservation_id, {}).get(
                    "provider_cleanup", {}).get(record.provider) is True
    for receipt_path in sorted(directory.glob(f"{recovery.reservation_id}-{record.provider}-cleanup-*.json")):
        if receipt_path.is_symlink():
            continue
        try:
            raw = receipt_path.read_bytes()
            receipt = json.loads(raw)
            digest = hashlib.sha256(raw).hexdigest()
            false_azure_candidate = (saved.provider == Provider.AZURE
                and receipt.get("absence_proved") is False
                and receipt.get("absent_resource_ids") == [])
            if (receipt_path.name != f"{recovery.reservation_id}-{record.provider}-cleanup-{digest[:16]}.json"
                    or receipt.get("provider") != record.provider
                    or receipt.get("reservation_id") != recovery.reservation_id
                    or receipt.get("deployment_id") != record.deployment_id
                    or (receipt.get("absence_proved") is not True and not false_azure_candidate)
                    or (receipt.get("absence_proved") is True and not receipt.get("absent_resource_ids"))):
                continue
            if (receipt_path.parent.resolve() != directory.resolve()
                    or stat.S_IMODE(receipt_path.stat().st_mode) & 0o077):
                continue
            if saved.provider == Provider.AWS:
                from .providers.aws import AwsCleanupResult
                result = AwsCleanupResult.model_validate(receipt["cleanup_result"])
                expected_ids = _known_resource_ids(_expected_journal(saved))
                state = json.loads(_expected_journal(saved).read_text(encoding="utf-8"))
                expected_ids.extend(_nested_resource_ids(state.get("safety", {})))
                # Pre-VM cleanup receipts also include prospective role/document
                # targets independently proved absent and saved by the driver.
                expected_ids.extend(_nested_resource_ids(state.get("cleanup_safety_targets", {})))
                if set(expected_ids) != set(receipt["absent_resource_ids"]):
                    continue
            elif saved.provider == Provider.GCP:
                from .providers.gcp import GcpCleanupResult
                result = GcpCleanupResult.model_validate(receipt["cleanup_result"])
                journal = _expected_journal(saved)
                state = json.loads(journal.read_text(encoding="utf-8"))
                expected_ids = (_journal_ids(journal, "observed_resources")
                    + _journal_ids(journal, "observed_disks")
                    + _nested_resource_ids(state.get("templates", {}))
                    + _nested_resource_ids(state.get("observed_resources", {}))
                    + _nested_resource_ids(state.get("observed_disks", [])))
                precreation_selector = (_gcp_precreation_selector(record, saved, recovery, result, state)
                    if not expected_ids else None)
                if precreation_selector:
                    expected_ids = [precreation_selector]
                    if receipt.get("absence_identity_kind") != "source_bound_selector":
                        continue
                elif receipt.get("absence_identity_kind") == "source_bound_selector":
                    continue
                if set(expected_ids) != set(receipt["absent_resource_ids"]):
                    continue
            else:
                from .azure_provider import AzureCleanupResult
                result = AzureCleanupResult.model_validate(receipt["cleanup_result"])
                if (result.identity.run_id != saved.deployment.run_id
                        or result.identity.deployment_id != saved.deployment.deployment_id
                        or result.identity.provider != str(saved.provider)):
                    continue
                selected_ids = set(saved.expiry_request.target_selector.split(";"))
                owned_expiry_ids = _azure_owned_expiry_resource_ids(saved, result)
                if owned_expiry_ids is None:
                    continue
                if false_azure_candidate:
                    # Preserve the original false receipt byte-for-byte. The
                    # new receipt names it by hash and records only identities
                    # derived from the immutable saved request and cleanup
                    # result's exact owned Automation inventory.
                    if (not owned_expiry_ids or receipt.get("absence_identity_kind") != "provider_resource_ids"
                            or not _result_is_absent(saved.provider, result,
                                sorted(selected_ids | set(owned_expiry_ids)), azure_saved=saved)):
                        continue
                    source_link = {"name": receipt_path.name, "sha256": digest}
                    correction = {"schema_version": 1, "provider": record.provider,
                        "reservation_id": recovery.reservation_id,
                        "deployment_id": record.deployment_id,
                        "occurred_at": receipt.get("occurred_at"),
                        "cleanup_result": result.model_dump(mode="json"),
                        "absence_proved": True,
                        "absence_identity_kind": "source_bound_azure_cleanup_result",
                        "absent_resource_ids": sorted(selected_ids | set(owned_expiry_ids)),
                        "replayed_from": source_link}
                    correction_raw = (json.dumps(correction, sort_keys=True, indent=2) + "\n").encode()
                    correction_digest = hashlib.sha256(correction_raw).hexdigest()
                    correction_path = directory / (
                        f"{recovery.reservation_id}-{record.provider}-cleanup-{correction_digest[:16]}.json")
                    correction_path, correction_raw = _private_receipt(correction_path, correction)
                    receipt_path, raw, receipt, digest = (correction_path, correction_raw,
                        correction, correction_digest)
                elif not selected_ids <= set(receipt["absent_resource_ids"]):
                    continue
                if not (selected_ids | set(owned_expiry_ids)) <= set(receipt["absent_resource_ids"]):
                    continue
                replayed_from = receipt.get("replayed_from")
                if replayed_from is not None:
                    if (receipt.get("absence_identity_kind") != "source_bound_azure_cleanup_result"
                            or not isinstance(replayed_from, dict) or set(replayed_from) != {"name", "sha256"}
                            or not isinstance(replayed_from.get("name"), str)
                            or Path(replayed_from["name"]).name != replayed_from["name"]
                            or not re.fullmatch(r"[a-f0-9]{64}", str(replayed_from.get("sha256", "")))):
                        continue
                    source_path = directory / replayed_from["name"]
                    if source_path.is_symlink() or not source_path.is_file():
                        continue
                    source_raw = source_path.read_bytes()
                    try:
                        source_receipt = json.loads(source_raw)
                    except (UnicodeDecodeError, json.JSONDecodeError):
                        continue
                    if (hashlib.sha256(source_raw).hexdigest() != replayed_from["sha256"]
                            or source_path.name != (f"{recovery.reservation_id}-{record.provider}-cleanup-"
                                f"{replayed_from['sha256'][:16]}.json")
                            or source_receipt.get("absence_proved") is not False
                            or source_receipt.get("absent_resource_ids") != []
                            or source_receipt.get("absence_identity_kind") != "provider_resource_ids"
                            or source_receipt.get("cleanup_result") != receipt.get("cleanup_result")
                            or source_receipt.get("occurred_at") != receipt.get("occurred_at")
                            or source_receipt.get("provider") != record.provider
                            or source_receipt.get("reservation_id") != recovery.reservation_id
                            or source_receipt.get("deployment_id") != record.deployment_id):
                        continue
            if not _result_is_absent(saved.provider, result, receipt["absent_resource_ids"],
                    gcp_precreation_selector=(precreation_selector if saved.provider == Provider.GCP else None),
                    azure_saved=(saved if saved.provider == Provider.AZURE else None)):
                continue
            if (receipt_path.parent.resolve() != directory.resolve()
                    or stat.S_IMODE(receipt_path.stat().st_mode) & 0o077):
                continue
            event_id = f"cleanup-{recovery.reservation_id}-{record.provider}-{digest[:16]}"
            event = Reconciliation(event_id=event_id, reservation_id=recovery.reservation_id,
                provider=record.provider, source_sha256=digest,
                incurred_usd=None, actual=False, cleanup_verified_absent=True,
                billable_resources_present=False, cleanup_status_reported=True, failure=None,
                occurred_at=datetime.fromisoformat(receipt["occurred_at"]), billing_final=False,
                billing_amount_kind="cumulative", released_funding_by_bucket={},
                source_path=str(receipt_path), absence_evidence_id=f"{record.provider}-cleanup-{digest[:16]}",
                absent_resource_ids=tuple(sorted(set(receipt["absent_resource_ids"]))))
            try:
                ledger.reconcile(event)
            except BaseException as exc:
                # A validated durable receipt is now the recovery source of
                # truth. Never fall through to another provider command when
                # the original F11 acknowledgement could not be persisted.
                raise RuntimeError("original F11 cleanup receipt reconciliation failed") from exc
            return ledger.inspect().get("reservations", {}).get(recovery.reservation_id, {}).get(
                "provider_cleanup", {}).get(record.provider) is True
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, KeyError, TypeError, ValueError):
            continue
    return False


def build_cleanup_runtime(*, recovery_path: Path, recovery: Any, current_session_id: str, runner: Any,
                          utc_now, monotonic_now):
    """Rebuild only the saved cleanup and reconciliation path; no admission or launch path."""
    from .admission import BudgetLedger
    from .orchestration import cleanup_lifecycle

    if not recovery.ledger_path or not recovery.ledger_scope_id or not recovery.reservation_id:
        raise ValueError("saved attempt lacks its original F11 ledger reference")
    ledger_path = Path(recovery.ledger_path)
    if ledger_path.is_symlink() or not ledger_path.is_file() or any(p.is_symlink() for p in ledger_path.parents):
        raise ValueError("saved original F11 ledger is unavailable or unsafe")
    ledger = BudgetLedger(ledger_path, scope_id=recovery.ledger_scope_id,
        utc_now=utc_now, monotonic_now=monotonic_now,
        controller_session_id=current_session_id)
    try:
        reservation_record = ledger.inspect()["reservations"][recovery.reservation_id]
    except (KeyError, TypeError) as exc:
        raise ValueError("saved reservation is missing from its original F11 ledger") from exc
    outputs: dict[str, tuple[Any, list[str]]] = {}

    def cleanup(record: Any):
        try:
            result, saved, absent_ids = cleanup_saved_provider(record, runner=runner,
                utc_now=utc_now, monotonic_now=monotonic_now)
            outputs[record.provider] = (result, absent_ids)
            return result
        except BaseException as exc:
            outputs[record.provider] = (None, [])
            raise

    def reconcile(record: Any, result: Any):
        output = outputs.get(record.provider)
        if output is not None and result is not output[0]:
            raise ValueError("cleanup callback result changed before reconciliation")
        return reconcile_saved_cleanup_result(record, result, recovery=recovery,
            ledger=ledger, utc_now=utc_now,
            provider_resource_ids=(output[1] if output is not None else None))

    return cleanup_lifecycle(Path(recovery_path), current_session_id=current_session_id,
        cleanup_actions={row.provider: cleanup for row in recovery.providers},
        reconcile=reconcile, ledger=ledger)
