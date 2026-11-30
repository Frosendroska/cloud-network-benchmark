"""Protected-input producer for the deterministic CAL replacement path.

The native variant consumes the actual instruction Source and closed-ledger
snapshot by path. All generated draft, card, ledger, provider output, and
archive material belongs below pytest's temporary directory.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml


_INPUTS = (
    "BASE_SETTINGS_PATH",
    "SOURCE02_PATH",
    "SOURCE02_SHA256",
    "CLOSED_LEDGER_PATH",
    "CLOSED_LEDGER_REVISION",
    "CLOSED_LEDGER_SHA256",
)


def _required_inputs() -> dict[str, str]:
    values = {key: os.environ.get(key, "") for key in _INPUTS}
    if any(not value for value in values.values()):
        pytest.skip("protected CAL replacement inputs are not configured")
    return values


def _sha(path: Path) -> str:
    if path.is_symlink() or not path.is_file():
        raise AssertionError("protected input must be an existing regular file")
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _source_ref(path: Path, expected_sha256: str) -> dict[str, str]:
    from cloud_network_benchmark.calibration_plan_authority import (
        SOURCE_SHA256, validate_instruction_source,
    )

    if expected_sha256 != SOURCE_SHA256 or _sha(path) != expected_sha256:
        raise AssertionError("Source 02 does not match the immutable instruction pin")
    ref = {"path": str(path.resolve(strict=True)), "sha256": expected_sha256}
    validate_instruction_source(ref)
    return ref


def _write_synthetic_auxiliary_cleanup_card(stage: dict, root: Path,
        *, created_at: datetime) -> Path | None:
    """Use the generated exact CAL cohort scope for the TEMP cleanup fixture."""
    scope_ref = stage.get("azure_auxiliary_cleanup_scope")
    if not isinstance(scope_ref, dict):
        return None
    scope_path = Path(scope_ref["path"]).resolve(strict=True)
    scope_bytes = scope_path.read_bytes()
    scope_sha = hashlib.sha256(scope_bytes).hexdigest()
    if scope_sha != scope_ref.get("sha256"):
        raise AssertionError("generated Azure cleanup cohort scope changed")
    scope = json.loads(scope_bytes)
    card_path = Path(scope_ref["card_path"])
    decision_path = root / "synthetic-azure-cleanup-decision.txt"
    decision_path.write_text(
        "SYNTHETIC OFFLINE TEST ONLY: no Azure cleanup authority\n",
        encoding="utf-8")
    card = {"schema_version": 1, "approval_status": "approved",
        "action": "delete_exact_auto_created_network_watcher_and_empty_parent",
        "profile": scope["profile"], "cohort_id": scope["cohort_id"],
        "subscription_id": scope["subscription_id"], "region": scope["region"],
        "resource_group_id": scope["resource_group_id"], "watcher_id": scope["watcher_id"],
        "cohort_manifest_path": str(scope_path), "cohort_manifest_sha256": scope_sha,
        "owners": scope["owners"],
        "expected_watcher_create_caller": "00000000-0000-0000-0000-000000000001",
        "expected_owned_write_caller": "00000000-0000-0000-0000-000000000002",
        "maximum_leaf_deletes": 1, "maximum_group_deletes": 1,
        "source_path": str(scope_path), "source_sha256": scope_sha,
        "decision_source_path": str(decision_path),
        "decision_source_sha256": hashlib.sha256(decision_path.read_bytes()).hexdigest(),
        "approved_by": "synthetic-offline-test", "approved_at_utc": created_at.isoformat(),
        "not_before_utc": (created_at - timedelta(minutes=1)).isoformat(),
        "not_after_utc": (created_at + timedelta(hours=6)).isoformat()}
    card_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    card_path.write_text(json.dumps(card, sort_keys=True) + "\n", encoding="utf-8")
    card_path.chmod(0o600)
    return card_path


@pytest.mark.parametrize("scenario", ["healthy", "altered-plan", "failed-peer"],
    ids=["healthy-plan", "altered-plan", "failed-peer"])
def test_cal_replacement_generated_public_join(repository_root, tmp_path, monkeypatch,
        scenario):
    """Generate a TEMP fixed-batch DRAFT and typed replacement card.

    The actual lifecycle router is installed in the remainder of this test;
    this producer deliberately derives its card binding from the generated
    CAL parent/children and the production financial binding API.
    """
    from cloud_network_benchmark.campaign import CampaignDriver
    from cloud_network_benchmark.campaign_draft import create_draft_bundle, load_and_verify_draft
    from cloud_network_benchmark.calibration_plan_authority import SOURCE_SHA256
    from cloud_network_benchmark.config import resolve_campaign
    from cloud_network_benchmark.financial_controls import (
        CheckedSource, FinancialAuthorization, Source, financial_binding,
    )
    from cloud_network_benchmark.lifecycle_runtime import (
        build_admission_request, load_initialized_campaign, load_runtime_config,
    )
    from cloud_network_benchmark.admission import load_cost_inputs
    from tests.integration import test_f09_aws_runtime_factory as aws_fixture
    from tests.integration import test_f09_multi_provider_factory as lifecycle_fixture
    from decimal import Decimal, localcontext

    inputs = _required_inputs()
    base_settings_path = Path(inputs[_INPUTS[0]]).resolve(strict=True)
    source_ref = _source_ref(Path(inputs[_INPUTS[1]]).resolve(strict=True),
        inputs[_INPUTS[2]])
    closed_path = Path(inputs[_INPUTS[3]]).resolve(strict=True)
    closed_bytes = closed_path.read_bytes()
    closed_sha = hashlib.sha256(closed_bytes).hexdigest()
    if closed_sha != inputs[_INPUTS[5]]:
        raise AssertionError("closed-ledger snapshot differs from supplied digest")
    closed = json.loads(closed_bytes)
    closed_revision = int(inputs[_INPUTS[4]])
    if closed.get("revision") != closed_revision:
        raise AssertionError("closed-ledger snapshot differs from supplied revision")

    settings = copy.deepcopy(yaml.safe_load(base_settings_path.read_text(encoding="utf-8")))
    if not isinstance(settings, dict):
        raise AssertionError("base settings must be a mapping")
    temp_root = tmp_path.resolve()
    state_root = temp_root / "private"
    configured_results_root = os.environ.get("CAL_JOINED_RESULTS_ROOT", "")
    if not configured_results_root:
        raise AssertionError("CAL_JOINED_RESULTS_ROOT must name a pre-created repository-owned result directory")
    results_root = Path(configured_results_root).absolute()
    owning_repository = Path(repository_root).resolve(strict=True)
    if (results_root == owning_repository or not results_root.is_relative_to(owning_repository)
            or not results_root.is_dir()):
        raise AssertionError("CAL joined results root must be a pre-created directory inside the owning repository")
    if results_root.resolve(strict=True) != (owning_repository / "results").resolve(strict=True):
        raise AssertionError("CAL joined results root must use the standard repository/results base")
    cursor = owning_repository
    for part in results_root.relative_to(owning_repository).parts:
        cursor = cursor / part
        if cursor.is_symlink():
            raise AssertionError("CAL joined results root must not traverse repository symlinks")
    ledger_path = state_root / "replacement-ledger.json"
    state_root.mkdir(mode=0o700)
    settings["backup_destination"] = str(temp_root / "exports")
    settings.pop("notification_hook", None)
    from tests.support.reduced_archive_protocol import synthetic_archive_sink_settings
    settings["archive_sink"] = synthetic_archive_sink_settings(temp_root / "archive-inputs")
    settings["archive_sink"]["restore_path"] = str(temp_root / "archive-restore")
    Path(settings["archive_sink"]["restore_path"]).mkdir(mode=0o700)
    settings["state_root"] = str(state_root)
    settings["results_root"] = str(results_root)
    settings.setdefault("ledger", {})["path"] = str(ledger_path)
    settings["calibration_plan_authority_source"] = source_ref
    settings.setdefault("stage_inputs", {}).setdefault("calibration", {})[
        "start_policy"] = "independent_ready"
    batch_id = f"CAL-REPLACEMENT-TEMP-{os.urandom(8).hex()}"
    settings.setdefault("pricing", {}).setdefault("cal_s1_scope", {}).update(
        batch_id=batch_id, scope_id=settings["ledger"]["scope_id"])
    now = datetime.now(timezone.utc).replace(microsecond=0)
    monkeypatch.setattr(lifecycle_fixture, "NOW", now)
    monkeypatch.setattr(aws_fixture, "NOW", now)
    lifecycle_clock = lifecycle_fixture.Clock()
    real_monotonic = time.monotonic
    lifecycle_clock.utc_now = lambda: now + timedelta(seconds=lifecycle_clock._offset())
    lifecycle_clock.monotonic = lambda: real_monotonic() + lifecycle_clock._offset()
    original_clock_sleep = lifecycle_clock.sleep

    def bounded_clock_sleep(seconds):
        original_clock_sleep(seconds)
        time.sleep(min(max(float(seconds), 0.0), 0.005))

    lifecycle_clock.sleep = bounded_clock_sleep
    lifecycle_fixture._bridge_gcp_monotonic(monkeypatch, lifecycle_clock)
    from cloud_network_benchmark.providers import aws as aws_provider

    class AwsMonotonicBridge:
        def __getattr__(self, name):
            return getattr(time, name)

        @staticmethod
        def monotonic():
            return lifecycle_clock.monotonic()

    # Keep AWS's module-local monotonic reads on the same bounded epoch as
    # lifecycle reservation evidence, without changing stdlib time globally.
    monkeypatch.setattr(aws_provider, "time", AwsMonotonicBridge())
    # Start promptly so the prepared workflow cap anchor is not artificially
    # moved into the future while the supervisor advances its bounded clock.
    start = now + timedelta(seconds=5)
    window = {"not_before_utc": start.isoformat(),
        "not_after_utc": (start + timedelta(hours=5)).isoformat()}
    cal_inputs = settings["stage_inputs"]["calibration"]
    cal_inputs.update(workflow_profile="all_cloud_calibration_v1",
        execution_window_utc=window, dispatch_window_utc=dict(window),
        start_policy="independent_ready")
    settings["approvals"].setdefault("calibration_authorized", {}).setdefault(
        "fields", {}).update(execution_window_utc=window,
        dispatch_window_utc=dict(window))
    settings["pricing"]["workflow_profiles"] = ["all_cloud_calibration_v1"]
    settings["approvals"].pop("paid_authorization", None)
    settings["ledger"]["scope_id"] = closed["scope_id"]

    # Only read-only identity checks are intercepted; the public draft builder,
    # stage preparer, saved-plan authority, and lifecycle entrypoint stay real.
    import cloud_network_benchmark.campaign_inputs as campaign_inputs
    monkeypatch.setattr(campaign_inputs, "check_provider_identities", lambda _providers: [])
    from cloud_network_benchmark.validation_profiles import CALIBRATION_PROFILE
    from decimal import Decimal
    retained_consumed: dict[str, Decimal] = {}
    for row in closed.get("reservations", {}).values():
        for bucket, amount in row.get("funding_moves", {}).items():
            released = Decimal(row.get("released_by_bucket", {}).get(bucket, "0"))
            retained_consumed[bucket] = retained_consumed.get(bucket, Decimal("0")) + max(
                Decimal(amount) - released, Decimal("0"))
    funding_buckets = ("primary", "replacements", "tax", "uncertainty")
    funding_base = {bucket: Decimal(closed.get("funding_remaining", {}).get(bucket, "0"))
        + retained_consumed.get(bucket, Decimal("0")) for bucket in funding_buckets}
    candidate_payload = campaign_inputs._cost_payload(settings, repository_root,
        stage="calibration", draft=True)
    candidate_additions = dict.fromkeys(funding_buckets, Decimal("0"))
    for provider_row in candidate_payload["provider_run_envelope_templates"][
            "exp-001-calibration"].values():
        for component in provider_row["components"].values():
            bucket = component["funding_bucket"]
            if bucket not in candidate_additions:
                raise AssertionError("generated CAL envelope uses an unconfigured funding bucket")
            candidate_additions[bucket] += Decimal(component["amount_usd"])
    if candidate_additions["tax"] != 0 or candidate_additions["replacements"] != 0:
        raise AssertionError("replacement CAL adds no tax or replacement funding")
    with localcontext() as decimal_context:
        decimal_context.prec = 80
        settings["pricing"]["funding"].update({bucket: str(funding_base[bucket]
            + candidate_additions[bucket]) for bucket in funding_buckets})
    settings_path = temp_root / "operator-settings.yaml"
    settings_path.write_text(yaml.safe_dump(settings, sort_keys=False), encoding="utf-8")
    draft_path = state_root / "replacement-draft.json"
    stage_clock_now = lifecycle_clock.utc_now().astimezone(timezone.utc)
    expected_stage_id = None
    exclusion_path = owning_repository / ".git" / "info" / "exclude"
    if (exclusion_path.is_symlink() or not exclusion_path.is_file()
            or (owning_repository / ".git").is_symlink()):
        raise AssertionError("native joined fixture requires the owning repository's regular git exclude file")
    real_uuid_module = campaign_inputs.uuid

    class StageUuidProxy:
        registered = False

        def __getattr__(self, name):
            return getattr(real_uuid_module, name)

        def uuid4(self):
            nonlocal expected_stage_id
            value = real_uuid_module.uuid4()
            if not self.registered:
                self.registered = True
                expected_stage_id = (f"calibration-{stage_clock_now:%Y%m%dT%H%M%SZ}-"
                    f"{value.hex[:8]}")
                generated_results = results_root / expected_stage_id
                if generated_results.exists() or generated_results.is_symlink():
                    raise AssertionError("generated CAL results path already exists")
                pattern = f"/results/{expected_stage_id}/"
                current = exclusion_path.read_bytes()
                if pattern.encode() in current.splitlines():
                    raise AssertionError("fresh generated CAL results exclusion unexpectedly exists")
                with exclusion_path.open("ab") as stream:
                    if current and not current.endswith(b"\n"):
                        stream.write(b"\n")
                    stream.write(pattern.encode("ascii") + b"\n")
                    stream.flush()
                    os.fsync(stream.fileno())
            return value

    campaign_inputs.uuid = StageUuidProxy()
    try:
        stage = campaign_inputs.prepare_stage({"stage": "calibration"}, settings,
            repository_root, state_root, results_root,
            type("FrozenStageClock", (), {"utc_now": staticmethod(lambda: stage_clock_now)})(),
            draft=True)
    finally:
        campaign_inputs.uuid = real_uuid_module
    if (stage.get("stage_id") != expected_stage_id
            or Path(stage.get("results_root", "")).resolve(strict=False)
                != results_root / str(expected_stage_id)
            or not (exclusion_path.read_bytes().splitlines().count(
                f"/results/{expected_stage_id}/".encode()) == 1)):
        raise AssertionError("generated CAL results path and pre-write repository exclusion differ")
    cal_plan_path = repository_root / "plans/calibration.yaml"
    bundle = create_draft_bundle(plan={"plans": [{"path": str(cal_plan_path),
        "stage": "calibration"}], "batch_id": batch_id}, stages=[stage],
        output_path=draft_path,
        missing_prerequisites={stage["stage_id"]: stage.get("pending_prerequisites", [])},
        preparer=campaign_inputs.prepare_stage)
    cleanup_card_path = _write_synthetic_auxiliary_cleanup_card(stage,
        temp_root, created_at=now)
    draft = load_and_verify_draft(draft_path,
        allow_frozen_auxiliary_cleanup_for=stage["stage_id"],
        require_frozen_auxiliary_cleanup=False)
    if bundle.get("draft_sha256") != draft.get("draft_sha256"):
        raise AssertionError("public draft builder returned a different frozen draft")
    cal_stages = [row for row in draft["stages"] if row.get("stage") == "calibration"]
    if len(cal_stages) != 1:
        raise AssertionError("generated fixed batch must contain one CAL stage")
    cal_stage = cal_stages[0]
    driver = CampaignDriver(clock=lifecycle_clock, sleep=lifecycle_clock.sleep)
    if (len(cal_stage.get("entries", [])) != 1
            or cal_stage["entries"][0].get("entry_id") != "CAL-S1"):
        raise AssertionError("generated replacement stage is not exact CAL-S1")
    entry = cal_stage["entries"][0]
    runtime = load_runtime_config(Path(entry["runtime_config_path"]),
        selected_providers={"aws", "azure", "gcp"}, allow_missing_approval_evidence=True)
    if (runtime.get("calibration_plan_authority_source") != source_ref
            or runtime.get("measurement_start_barrier", {}).get("start_policy") != "independent_ready"
            or runtime.get("calibration_manual_review_fallback") is not False):
        raise AssertionError("generated CAL runtime is missing deterministic Source 02 policy")
    parent, children = load_initialized_campaign(Path(entry["parent_manifest_path"]),
        repository_root=repository_root, config_path=Path(entry["config_path"]))
    campaign, _ = resolve_campaign(Path(entry["config_path"]), repository_root)
    costs = load_cost_inputs(Path(entry["cost_inputs_path"]))
    request, plan = build_admission_request(campaign=campaign, parent=parent,
        children=children, costs=costs, runtime=runtime,
        controller_session_id=cal_stage["controller_session_id"])
    binding = financial_binding(plan, request)
    if (binding.get("mode") != "calibration"
            or binding.get("config_id") != "exp-001-calibration"
            or len(binding.get("run_ids", {})) != 3):
        raise AssertionError("production financial binding did not describe the generated CAL child set")

    reservations = closed.get("reservations", {})
    predecessor_candidates = [
        reservation_id for reservation_id, row in reservations.items()
        if isinstance(row, dict)
        and row.get("financial_terminal_state") != "cancelled_unused"
        and row.get("financial_cancellation") is None
        and row.get("financial", {}).get("cal_approval") is not None
        and row.get("financial", {}).get("cal_replacement_decision") is None
        and row.get("financial", {}).get("binding", {}).get("mode") == "calibration"
    ]
    if len(predecessor_candidates) != 1:
        raise AssertionError("closed snapshot must resolve exactly one non-cancelled paid CAL predecessor")
    predecessor_row = reservations[predecessor_candidates[0]]

    # The supplied typed card is retained as a model-shaped TEMP fixture; its
    # entry and replacement decision bind the generated CAL identities.
    predecessor_authority = Source.model_validate(
        predecessor_row["financial"].get("authority", {}))
    template = FinancialAuthorization.model_validate(predecessor_authority.json())
    card_data = template.model_dump(mode="json")
    card_data.update(batch_id=batch_id, stage_id=cal_stage["stage_id"],
        ledger_scope_id=cal_stage["scope_id"], approved_run_count=3,
        entries=[binding], cal_approval=None)
    now = lifecycle_clock.utc_now().replace(microsecond=0)
    card_data.update(evidence_id=f"SYNTHETIC-CAL-REPLACEMENT-{os.urandom(4).hex()}",
        approved_by="SYNTHETIC-OFFLINE-TEST", approved_at=now.isoformat(),
        valid_from=(now - timedelta(minutes=1)).isoformat(),
        valid_until=min(datetime.fromisoformat(template.valid_until.isoformat()),
            now + timedelta(hours=12)).isoformat())
    card_data["price"]["path"] = costs.source_path
    card_data["price"]["sha256"] = costs.payload_sha256
    external_path = os.environ.get("EXTERNAL_LIABILITIES_PATH", "")
    external_sha = os.environ.get("EXTERNAL_LIABILITIES_SHA256", "")
    if bool(external_path) != bool(external_sha):
        raise AssertionError("external-liability Source path and SHA must be supplied together")
    if external_path:
        external_file = Path(external_path).resolve(strict=True)
        external_bytes = external_file.read_bytes()
        if hashlib.sha256(external_bytes).hexdigest() != external_sha:
            raise AssertionError("external-liability Source differs from its supplied digest")
        external_payload = json.loads(external_bytes)
        external_reference = {"path": str(external_file), "sha256": external_sha,
            "official_urls": external_payload.get("official_urls"),
            "checked_at": external_payload.get("checked_at"),
            "valid_until": external_payload.get("valid_until")}
        card_data["external_liabilities"] = CheckedSource.model_validate(
            external_reference).model_dump(mode="json")
        card_data["other_gross_eur"] = str(external_payload["gross_eur"])
        card_data["other_personal_cash_eur"] = str(external_payload["personal_cash_eur"])
    card_data["cal_replacement_decision"] = {
        "schema_version": 1,
        "kind": "cal-replacement-financial-decision-v1",
        "source": source_ref,
        "predecessor_reservation_id": predecessor_candidates[0],
        "closed_ledger_revision": closed_revision,
        "closed_ledger_sha256": closed_sha,
        "batch_id": batch_id,
        "stage_id": cal_stage["stage_id"],
        "run_ids": binding["run_ids"],
        "normalized_cost_sha256": costs.payload_sha256,
    }
    card_path = temp_root / "synthetic-replacement-card.json"
    card_path.write_text(json.dumps(card_data, sort_keys=True) + "\n", encoding="utf-8")
    card_path.chmod(0o600)
    card = FinancialAuthorization.model_validate_json(card_path.read_bytes())
    approval = settings.setdefault("approvals", {}).setdefault("paid_authorization", {})
    approval.update(confirmed=True, source=str(card_path),
        sha256=hashlib.sha256(card_path.read_bytes()).hexdigest())
    settings["approvals"]["paid_authorization"] = approval
    # The protected NOT-READY settings deliberately omit these declarations.
    # Keep activation's regular gate validation enabled with explicit local,
    # non-operative test evidence; the genuine paid_acceptance Source remains
    # the one supplied by the protected settings.
    synthetic_gate_source = temp_root / "synthetic-offline-gate-input.txt"
    synthetic_gate_source.write_text(
        "SYNTHETIC OFFLINE TEST ONLY: no F10 qualification or quota approval\n",
        encoding="utf-8")
    for gate_name in ("f10_offline", "quota_review"):
        settings["approvals"][gate_name] = {"confirmed": True,
            "source": str(synthetic_gate_source),
            "fields": {"fixture_scope": "synthetic-offline-test-only"}}
    settings_path.write_text(yaml.safe_dump(settings, sort_keys=False), encoding="utf-8")

    # Install the exact protected closed snapshot only in the disposable
    # ledger. The snapshot itself remains unchanged throughout the run.
    from tests.integration.test_reduced_operator_chain import (
        _ActualCliPopenBoundary, _install_cli_output_routers,
        _install_exact_temp_ledger_snapshot,
    )
    from tests.support.reduced_command_router import ReducedCommandRouter
    from tests.support.reduced_plan_protocol import ReducedPlanProtocol
    from tests.unit.test_gcs_archive import FakeGCS
    from cloud_network_benchmark import (
        gcs_archive, lifecycle_adapters, lifecycle_cli, terraform_plan,
    )
    import subprocess

    runtime_archive_sink = json.loads(json.dumps(runtime.get("archive_sink"), default=str))
    if runtime_archive_sink != settings["archive_sink"]:
        raise AssertionError("frozen CAL runtime does not bind the pre-DRAFT synthetic archive sink")
    temp_ledger = _install_exact_temp_ledger_snapshot(closed_path, ledger_path,
        scope_id=cal_stage["scope_id"])
    if ledger_path.read_bytes() != closed_bytes:
        raise AssertionError("disposable ledger snapshot differs from the protected source")

    router = ReducedCommandRouter(remote_root=temp_root / "native-guest-fixtures",
        repository_root=repository_root, clock=lifecycle_clock)
    original_remote_for = router._remote_for

    def bind_frozen_bootstrap_and_failure(provider, run_id, deployment_id):
        responder = original_remote_for(provider, run_id, deployment_id)
        if hasattr(router, "cal_bootstrap_config"):
            responder.cal_bootstrap_config = router.cal_bootstrap_config
        if scenario == "failed-peer" and provider == "aws":
            responder.partial_after_first_unit = True
        return responder

    router._remote_for = bind_frozen_bootstrap_and_failure
    router.install_hook_observers(monkeypatch, lifecycle_adapters)
    plan_protocol = ReducedPlanProtocol(repository_root)
    rejected_plan_scopes = []
    if scenario == "altered-plan":
        original_document = plan_protocol._document

        def document_with_unsafe_resource(provider, root, variables):
            document = original_document(provider, root, variables)
            if provider == "gcp" and Path(root).name == "pair":
                if not document.get("resource_changes"):
                    raise AssertionError("GCP plan fixture has no source-shaped resource change")
                extra = copy.deepcopy(document["resource_changes"][0])
                extra["address"] = "google_compute_instance.cnb_unsafe_extra"
                document["resource_changes"].append(extra)
            return document

        monkeypatch.setattr(plan_protocol, "_document", document_with_unsafe_resource)
        original_validate_scope = terraform_plan.validate_scope

        def observe_actual_unsafe_scope(plan, provider, root, variables):
            addresses = [row.get("address") for row in plan.get("resource_changes", [])
                if isinstance(row, dict)]
            try:
                return original_validate_scope(plan, provider, root, variables)
            except terraform_plan.PlanReviewError as exc:
                if "google_compute_instance.cnb_unsafe_extra" in addresses:
                    rejected_plan_scopes.append({"provider": provider,
                        "root": Path(root).name, "addresses": addresses,
                        "reason": str(exc)})
                raise

        monkeypatch.setattr(terraform_plan, "validate_scope", observe_actual_unsafe_scope)
    router.install_plan_protocol(plan_protocol)
    router.install_command_boundary(monkeypatch)
    class TrackingFakeGCS(FakeGCS):
        def __init__(self):
            super().__init__()
            self.downloaded = []

        def download(self, key, destination, **kwargs):
            self.downloaded.append(key)
            return super().download(key, destination, **kwargs)

    fake_gcs = TrackingFakeGCS()
    monkeypatch.setattr(gcs_archive, "google_cloud_storage_backend",
        lambda _source_settings: fake_gcs)
    stdout_router, stderr_router = _install_cli_output_routers(monkeypatch)
    cli_boundary = _ActualCliPopenBoundary(stdout_router, stderr_router,
        run_clock=lifecycle_clock, original_popen=subprocess.Popen,
        guest_execution_root=temp_root / "native-guest-fixtures")
    monkeypatch.setattr(subprocess, "Popen", cli_boundary)
    original_runtime_loader = lifecycle_cli.load_runtime_config

    def runtime_loader(*args, **kwargs):
        loaded = original_runtime_loader(*args, **kwargs)
        loaded["sleep"] = lifecycle_clock.sleep
        router.cal_bootstrap_config = loaded["access"]["bootstrap"]
        return loaded

    monkeypatch.setattr(lifecycle_cli, "load_runtime_config", runtime_loader)
    from cloud_network_benchmark.providers.aws import AwsProviderDriver
    aws_creation_errors = []
    aws_cleanup_results = []
    original_aws_provision = AwsProviderDriver.provision
    original_aws_cleanup = AwsProviderDriver.cleanup

    def capture_aws_provision_error(driver, deployment):
        try:
            return original_aws_provision(driver, deployment)
        except Exception as exc:
            aws_creation_errors.append({"type": type(exc).__name__,
                "category": getattr(exc, "category", None),
                "action_id": getattr(exc, "action_id", None), "message": str(exc)})
            raise

    def capture_aws_cleanup_result(driver, deployment):
        try:
            cleanup = original_aws_cleanup(driver, deployment)
        except Exception as exc:
            aws_cleanup_results.append({"type": type(exc).__name__,
                "category": getattr(exc, "category", None),
                "action_id": getattr(exc, "action_id", None), "message": str(exc)})
            raise
        failure = getattr(cleanup, "cleanup_failure", None)
        secondary = getattr(cleanup, "secondary_failures", ())
        aws_cleanup_results.append({"state": str(getattr(cleanup, "cleanup_state", None)),
            "failure": (None if failure is None else {"category": getattr(failure, "category", None),
                "action_id": getattr(failure, "action_id", None), "message": getattr(failure, "message", None)}),
            "secondary": [{"category": getattr(row, "category", None),
                "action_id": getattr(row, "action_id", None), "message": getattr(row, "message", None)}
                for row in secondary]})
        return cleanup

    monkeypatch.setattr(AwsProviderDriver, "provision", capture_aws_provision_error)
    monkeypatch.setattr(AwsProviderDriver, "cleanup", capture_aws_cleanup_result)
    def forbidden_review(*_args, **_kwargs):
        raise AssertionError("CAL replacement called manual plan review")
    monkeypatch.setattr(terraform_plan, "await_review", forbidden_review)

    activation = CampaignDriver(clock=lifecycle_clock, sleep=lifecycle_clock.sleep)
    activation_error = None
    try:
        result = activation.activate_frozen_draft(draft_path,
            stage_id=cal_stage["stage_id"], settings_path=settings_path,
            execute=True, root=repository_root)
    except BaseException as exc:
        activation_error = exc
    cli_boundary.join_all(timeout=180.0)
    if aws_creation_errors:
        raise AssertionError(f"actual AWS provision failed: {aws_creation_errors}")
    if any(row.get("type") or row.get("failure") or row.get("secondary")
            or row.get("state") not in {"CleanupState.SUCCEEDED", "succeeded", "CleanupState.SUCCEEDED"}
            for row in aws_cleanup_results):
        raise AssertionError(f"actual AWS cleanup result failed: {aws_cleanup_results}")
    if scenario == "altered-plan":
        assert len(rejected_plan_scopes) == 1, (
            "the actual GCP saved-plan validator did not inspect/reject the injected resource")
        rejected = rejected_plan_scopes[0]
        assert rejected["provider"] == "gcp" and rejected["root"] == "pair"
        assert "resource address scope" in rejected["reason"]
        assert "google_compute_instance.cnb_unsafe_extra" in rejected["addresses"]
        assert any(request.action_id.startswith("gcp-") and request.action_id.endswith("-plan")
            for request in router.requests), "the actual GCP saved-plan request was never routed"
        assert any(request.action_id.startswith("gcp-") and request.action_id.endswith("-show")
            for request in router.requests), "the actual GCP saved-plan JSON was never inspected"
        gcp_pair_apply = [request for request in router.requests
            if request.action_id == "gcp-pair-apply" and "apply" in request.argv]
        if gcp_pair_apply:
            raise AssertionError("altered GCP saved plan reached provider apply")
        assert _sha(closed_path) == closed_sha and closed_path.read_bytes() == closed_bytes
        return
    if scenario == "failed-peer":
        if activation_error is not None:
            raise activation_error
        assert result.get("status") in {"dispatched", "failed"}
        journal = json.loads(Path(result["journal"]).read_bytes())
        entry_result = journal["entries"]["CAL-S1"]["result"]
        assert entry_result.get("cleanup_open") is False
        from cloud_network_benchmark.campaign import _last_json_object
        lifecycle_report = _last_json_object(Path(entry_result["log"]))
        provider_rows = lifecycle_report.get("providers", {})
        assert set(provider_rows) == {"aws", "azure", "gcp"}
        assert provider_rows["aws"].get("execution_state") == "failed"
        assert provider_rows["aws"].get("cleanup_state") == "succeeded"
        assert provider_rows["aws"].get("measurement_failure_evidence")
        for provider in ("azure", "gcp"):
            row = provider_rows[provider]
            assert row.get("execution_state") == "succeeded"
            assert row.get("cleanup_state") == "succeeded"
            assert row.get("archive_status", {}).get("status") == "verified"
            responder = next(value for (name, _run_id, _deployment_id), value in router._remotes.items()
                if name == provider)
            assert any(action.startswith("f09-guest-run-") for action in responder.actions)
        assert fake_gcs.objects and fake_gcs.downloaded
        assert _sha(closed_path) == closed_sha and closed_path.read_bytes() == closed_bytes
        return
    if activation_error is not None:
        raise activation_error
    assert result.get("status") == "dispatched"
    assert router.requests, "activated CAL did not reach the provider-free command router"
    assert all(process.returncode is not None for process in cli_boundary.processes)
    assert not list(state_root.rglob("review-request.json")), "manual review request was written"
    decisions = list(state_root.rglob("machine-plan-decisions/*/*.json"))
    assert len(decisions) == 6, f"expected six automatic CAL plan receipts, got {len(decisions)}"
    receipts = [json.loads(path.read_bytes()) for path in decisions]
    assert all(row.get("decision", {}).get("decision") == "approved" for row in receipts)
    assert fake_gcs.objects, "CAL lifecycle did not save native provider archives to the fake GCS backend"
    assert fake_gcs.downloaded, "archive replay did not read back saved fake GCS objects"
    assert ledger_path.is_file()
    journal = json.loads(Path(result["journal"]).read_bytes())
    entries = journal.get("entries", {})
    if set(entries) != {"CAL-S1"}:
        raise AssertionError("public activation journal does not contain the generated CAL-S1 entry")
    journal_entry = entries["CAL-S1"]
    if (journal_entry.get("state") != "archive_pending_validation"
            or journal_entry.get("result", {}).get("cleanup_open") is not False):
        raise AssertionError("actual CAL lifecycle did not close provider cleanup before archive validation")
    from cloud_network_benchmark.campaign import _last_json_object
    from tests.support.reduced_archive_protocol import replay_and_reconcile_actual_capsule
    lifecycle_report = _last_json_object(Path(journal_entry["result"]["log"]))
    capsule = lifecycle_report.get("replay_capsule")
    if (lifecycle_report.get("status") != "archive_pending_validation"
            or not isinstance(capsule, dict)
            or capsule.get("status") != "archive_pending_replay"
            or set(capsule.get("providers", [])) != {"aws", "azure", "gcp"}):
        raise AssertionError("CAL lifecycle did not persist the actual three-provider replay capsule")
    parent_manifest = json.loads(Path(capsule["parent_manifest_path"]).read_bytes())
    replay_campaign_id = str(parent_manifest.get("campaign_id", ""))
    if not replay_campaign_id:
        raise AssertionError("replay capsule parent manifest has no campaign identity")
    replay_output = owning_repository / "results" / "analysis" / "archive-replays" / replay_campaign_id
    if replay_output.exists() or replay_output.is_symlink():
        raise AssertionError("generated CAL archive replay output already exists")
    replay_exclusion = f"/results/analysis/archive-replays/{replay_campaign_id}/"
    exclude_bytes = exclusion_path.read_bytes()
    if replay_exclusion.encode() in exclude_bytes.splitlines():
        raise AssertionError("fresh archive replay exclusion unexpectedly exists")
    with exclusion_path.open("ab") as stream:
        if exclude_bytes and not exclude_bytes.endswith(b"\n"):
            stream.write(b"\n")
        stream.write(replay_exclusion.encode("ascii") + b"\n")
        stream.flush()
        os.fsync(stream.fileno())
    archive = settings["archive_sink"]
    entry_staging = Path(archive["staging_directory"]) / "CAL-S1"
    entry_restore = Path(archive["restore_path"]) / "CAL-S1"
    entry_staging.mkdir(mode=0o700, parents=True, exist_ok=False)
    entry_restore.mkdir(mode=0o700, parents=True, exist_ok=False)
    replay_and_reconcile_actual_capsule(capsule_path=Path(capsule["path"]),
        expected_capsule_sha256=capsule["sha256"], backend=fake_gcs,
        bucket=archive["bucket"], archive_staging_root=entry_staging,
        materialization_root=entry_restore, repository_root=repository_root,
        maximum_part_bytes=archive["maximum_staging_bytes"],
        evaluated_at=lifecycle_clock.utc_now(), campaign_driver=activation,
        state_root=state_root, stage_id=cal_stage["stage_id"], entry_id="CAL-S1")
    final_journal = json.loads(Path(result["journal"]).read_bytes())
    if (final_journal["entries"]["CAL-S1"].get("state") != "complete"
            or final_journal["entries"]["CAL-S1"].get("result", {}).get(
                "archive_validation") != "valid"):
        raise AssertionError("native GCS readback/restore/replay did not validate and close the CAL entry")
    assert _sha(closed_path) == closed_sha and closed_path.read_bytes() == closed_bytes
    assert card.cal_replacement_decision is not None
    assert card.cal_replacement_decision.source.sha256 == SOURCE_SHA256
    assert _sha(closed_path) == closed_sha
    assert closed_path.read_bytes() == closed_bytes
