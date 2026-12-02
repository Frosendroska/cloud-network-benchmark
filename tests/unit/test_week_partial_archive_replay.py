import hashlib
import json
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from cloud_network_benchmark.archive_replay import write_batch_replay_capsule


def _receipt(provider: str, run_id: str) -> dict:
    now = datetime.now(timezone.utc).isoformat()
    closed = {"identity": {"provider": provider}, "deployment_id": f"dep-{provider}",
        "remote_workspace": "/var/lib/cnb/work", "declarations": [{
            "artifact_id": "native-file", "path": "native.txt", "path_template": None,
        "kind": "native-file", "producer": "vm_a", "unit_id": None,
            "expectation": "required"}], "items": [], "unavailable_items": {
                "native-file": {"role": "vm_a", "path": "native.txt", "reason": "not materialized in capsule test"}},
        "measurement_ended_at": now, "producers_closed_at": now,
        "closure_evidence": "test closed"}
    manifest = {"provider": provider, "run_id": run_id, "experiment_id": f"exp-{provider}",
        "closed_inventory": closed, "roles": [{"role": role, "files": [], "archive_bytes": 1}
            for role in ("vm_a", "vm_b")]}
    encoded = (json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n").encode()
    return {"status": "verified", "verified": True, "completion_generation": "gen-1",
        "manifest": manifest, "manifest_sha256": hashlib.sha256(encoded).hexdigest(),
        "run_id": run_id, "bucket": "week-fixture"}


def test_week_partial_capsule_retains_failed_peer_and_external_results_root(tmp_path: Path):
    repository = tmp_path / "repo"
    results = tmp_path / "stage-results"
    stage = results / "manifests"
    raw = results / "raw" / "healthy"
    stage.mkdir(parents=True)
    raw.mkdir(parents=True)
    parent = stage / "parent.json"
    child = stage / "healthy.json"
    parent.write_text('{"campaign_id":"week-1"}')
    child.write_text('{"run_id":"run-aws","provider":"aws"}')
    (raw / "context.json").write_text('{"initialized":true}')
    repository.mkdir()
    healthy = SimpleNamespace(provider="aws", execution_state="completed", cleanup_state="closed",
        values={}, stage_times={}, primary_failure=None, interrupted=False, creation_may_have_started=True)
    failed = SimpleNamespace(provider="azure", execution_state="failed", cleanup_state="closed",
        values={}, stage_times={}, primary_failure="provider_create_failed", interrupted=False,
        creation_may_have_started=True)
    capsule_path = tmp_path / "capsules" / "week.json"
    result = write_batch_replay_capsule(capsule_path, archives={"aws": _receipt("aws", "run-aws")},
        parent_manifest_path=parent, child_manifest_paths={"aws": child},
        result_roots={"aws": raw}, provider_results={"aws": healthy, "azure": failed},
        reservation={"reservation_id": "reservation-1"}, repository_root=repository,
        results_root=results, allow_partial_week=True, maximum_capsule_bytes=100_000)
    document = json.loads(capsule_path.read_text())
    assert document["week_partial"] is True
    assert set(document["archives"]) == {"aws"}
    assert document["provider_results"]["azure"]["primary_failure"] == "provider_create_failed"
    assert document["parent_path"] == "@approved-results/manifests/parent.json"
    assert document["result_paths"]["aws"] == "@approved-results/raw/healthy"
    assert result["providers"] == ["aws"]


def test_week_partial_capsule_rejects_path_outside_approved_results_root(tmp_path: Path):
    repository = tmp_path / "repo"
    results = tmp_path / "stage-results"
    repository.mkdir()
    results.mkdir()
    parent = results / "parent.json"
    parent.write_text('{}')
    child = tmp_path / "outside.json"
    child.write_text('{}')
    root = results / "raw"
    root.mkdir()
    (root / "context.json").write_text('{}')
    healthy = SimpleNamespace(provider="aws", execution_state="completed", cleanup_state="closed",
        values={}, stage_times={}, primary_failure=None, interrupted=False, creation_may_have_started=True)
    with pytest.raises(ValueError, match="approved results root"):
        write_batch_replay_capsule(tmp_path / "capsule.json", archives={"aws": _receipt("aws", "run-aws")},
            parent_manifest_path=parent, child_manifest_paths={"aws": child}, result_roots={"aws": root},
            provider_results={"aws": healthy}, reservation={}, repository_root=repository,
            results_root=results, maximum_capsule_bytes=100_000)


def test_week_partial_external_results_restore_native_once_and_keep_failed_parent(tmp_path: Path):
    from cloud_network_benchmark.archive_replay import restore_and_finalize_batch_capsule
    from cloud_network_benchmark.closed_archive import create_closed_archive
    from cloud_network_benchmark.contracts.admission import ReservationEvidence
    from cloud_network_benchmark.contracts.common import (CleanupState, Evidence, ExecutionState,
        FailureEvidence, Provider, StringEvidence, StructuredEvidence, VmRole)
    from cloud_network_benchmark.contracts.measurements import VmMetadata
    from cloud_network_benchmark.gcs_archive import publish_guest_archive_parts
    from cloud_network_benchmark.lifecycle_bundle import lifecycle_declarations
    from cloud_network_benchmark.lifecycle_runtime import load_initialized_campaign
    from cloud_network_benchmark.manifests import (StaticGitProvenance, initialize_campaign,
        recompute_parent_manifest, update_child_cleanup, update_child_execution)
    from cloud_network_benchmark.orchestration import ProviderLifecycleResult, ProviderStageOutcome
    from cloud_network_benchmark.retrieval import (RetrievalItem, RetrievalManifest,
        RetrievalResult)
    from cloud_network_benchmark.contracts.common import ArtifactExpectation
    from tests.unit.test_gcs_archive import Deadline, FakeGCS

    repository = Path(__file__).resolve().parents[2]
    results_root = tmp_path / "approved" / "results-final"
    config_path = repository / "configs/tests/exp-903-three-provider-smoke.yaml"
    initialized = initialize_campaign(config_path,
        repository, results_root, clock=lambda: datetime(2026, 12, 1, tzinfo=timezone.utc),
        token_source=lambda: "week-partial-test",
        design_git=StaticGitProvenance("b" * 40))
    parent_path = Path(initialized.parent_manifest_path)
    parent, children = load_initialized_campaign(parent_path, repository_root=repository,
        config_path=config_path)
    failed_at = datetime(2026, 12, 1, 0, 1, tzinfo=timezone.utc)
    for provider in ("azure", "gcp"):
        ref = next(row for row in parent.child_runs if str(row.provider) == provider)
        child_path = Path(ref.manifest_path)
        update_child_execution(child_path, ExecutionState.FAILED, failed_at,
            FailureEvidence(category="provider_create_failed", message=f"{provider} create failed",
                occurred_at=failed_at), parent_manifest_path=parent_path)
        update_child_cleanup(child_path, CleanupState.NOT_REQUIRED, failed_at,
            parent_manifest_path=parent_path)
    parent = recompute_parent_manifest(parent_path, failed_at, "synthetic WEEK peer failures retained")
    assert str(parent.aggregate_state) in {"failed", "partially_complete"}

    child = children["aws"]
    declarations = lifecycle_declarations(child.artifacts, mode=child.mode,
        measurement_units=child.measurement_units, schedule_supplied=False, build_observations=[])
    by_id = {row.artifact_id: row for row in declarations}
    metadata_decl, log_decl = by_id["vm_a_metadata"], by_id["sockperf_server_log"]
    now = datetime(2026, 12, 1, 0, 2, tzinfo=timezone.utc)
    metadata = VmMetadata(schema_version=2, deployment_id=child.deployment_id,
        vm_role=VmRole.VM_A, provider=Provider.AWS,
        cpu_model=StringEvidence(unavailable_reason="fixture"),
        nic_driver=StringEvidence(unavailable_reason="fixture"),
        acceleration=StringEvidence(unavailable_reason="fixture"),
        image=StringEvidence(unavailable_reason="fixture"),
        kernel=StringEvidence(unavailable_reason="fixture"),
        congestion_control=StringEvidence(unavailable_reason="fixture"),
        tool_versions=StructuredEvidence(unavailable_reason="fixture"),
        source_builds=StructuredEvidence(unavailable_reason="fixture"),
        documented_network_limit=StructuredEvidence(unavailable_reason="fixture"),
        mtu=Evidence[int](value=1460), observed_region=StringEvidence(value="eu-north-1"),
        observed_zone=StringEvidence(value="eu-north-1a"),
        physical_zone_id=StringEvidence(unavailable_reason="fixture"),
        actual_shape=StringEvidence(value="m7i.xlarge"))
    native_payloads = {"vm_a": {metadata_decl.path: metadata.model_dump_json().encode()},
        "vm_b": {log_decl.path: b"fixture closed server log\n"}}
    closed_items = []
    guest_archives = []
    guest_roots = {}
    for role, files in native_payloads.items():
        guest_root = tmp_path / "guest" / role
        archive_root = tmp_path / "guest-archives" / role
        guest_root.mkdir(parents=True)
        guest_roots[role] = guest_root
        for relative, content in files.items():
            destination = guest_root / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(content)
            declaration = metadata_decl if role == "vm_a" else log_decl
            closed_items.append(RetrievalItem(artifact_id=declaration.artifact_id,
                deployment_id=child.deployment_id, source_vm=f"{role}-id", source_role=role,
                source_path=f"/var/lib/cnb/work/{relative}", destination_path=relative,
                kind=declaration.kind, unit_id=None, expectation=ArtifactExpectation.REQUIRED,
                closed=True, expected_size_bytes=len(content),
                expected_sha256=hashlib.sha256(content).hexdigest(), timeout_seconds=30))
        archive_root.parent.mkdir(parents=True, exist_ok=True)
        guest_archives.append({"role": role, "archive_directory": str(archive_root),
            "manifest": create_closed_archive(guest_root, archive_root, max_part_bytes=65536)})
    closed = RetrievalManifest(identity={"experiment_id": child.experiment_id,
            "config_id": child.config_id, "campaign_id": child.campaign_id,
            "observation_id": child.observation_id, "run_id": child.run_id,
            "deployment_id": child.deployment_id, "provider": "aws", "replaces_run_id": None},
        deployment_id=child.deployment_id, remote_workspace="/var/lib/cnb/work",
        declarations=[metadata_decl, log_decl], items=closed_items,
        measurement_ended_at=now, producers_closed_at=now,
        closure_evidence="all selected native files closed before archive")

    backend = FakeGCS()
    staging = tmp_path / "upload-staging"
    staging.mkdir()
    def fetch(role, part):
        source = Path(next(row["archive_directory"] for row in guest_archives if row["role"] == role)) / part["path"]
        destination = staging / f"{role}-{part['path']}"
        shutil.copyfile(source, destination)
        return destination
    receipt = publish_guest_archive_parts(guest_archives=guest_archives, fetch_part=fetch,
        staging_directory=staging, backend=backend, bucket="week-fixture-archive", provider="aws",
        experiment_id=child.experiment_id, run_id=child.run_id,
        closed_inventory=closed.model_dump(mode="json"), maximum_part_bytes=65536,
        maximum_archive_bytes=1_000_000, minimum_controller_free_bytes=0,
        controller_quota_free_bytes=4_000_000, deadline=Deadline(), clock=lambda: 0.0)
    assert receipt["status"] == "verified" and receipt["completion_generation"]

    stage_times = {}
    for index, name in enumerate(("create", "measure", "close", "retrieve", "cleanup")):
        start = now + timedelta(seconds=index * 2)
        stage_times[name] = {"started_at": start, "finished_at": start + timedelta(seconds=1)}
    healthy = ProviderLifecycleResult(provider="aws", execution_state="succeeded",
        cleanup_state="succeeded", values={"retrieve": ProviderStageOutcome(stage="retrieve",
            succeeded=True, evidence=RetrievalResult(complete=False,
                archive_status={**receipt, "status": "verified", "verified": True}))},
        creation_may_have_started=True, stage_times=stage_times)
    failed = {provider: ProviderLifecycleResult(provider=provider, execution_state="failed",
        cleanup_state="not_required", primary_failure=f"{provider}_create_failed",
        creation_may_have_started=True) for provider in ("azure", "gcp")}
    reservation = ReservationEvidence(schema_version=2, campaign_id=child.campaign_id,
        reservation_id=Evidence[str](value="reservation-week-test"), state="reserved",
        reserved_cost_usd=Evidence[float](value=3.0),
        cap_started_at=Evidence[datetime](value=now), expires_at=Evidence[datetime](value=now + timedelta(hours=1)),
        cap_start_policy_id=StringEvidence(value="test-policy"), source_path="fixture.csv",
        source_sha256="c" * 64)
    capsule_path = tmp_path / "private" / "week-partial.json"
    capsule_path.parent.mkdir()
    result_roots = {"aws": Path(next(row.result_path for row in parent.child_runs
        if str(row.provider) == "aws"))}
    child_paths = {"aws": Path(next(row.manifest_path for row in parent.child_runs
        if str(row.provider) == "aws"))}
    capsule_result = write_batch_replay_capsule(capsule_path,
        archives={"aws": receipt}, parent_manifest_path=parent_path,
        child_manifest_paths=child_paths, result_roots=result_roots,
        provider_results={"aws": healthy, **failed}, reservation=reservation,
        repository_root=repository, results_root=results_root, allow_partial_week=True,
        maximum_capsule_bytes=4_000_000)
    capsule_hash = capsule_result["sha256"]
    assert capsule_result["providers"] == ["aws"]
    assert capsule_result["week_partial"] is True

    downloads = []
    original_download = backend.download
    def counted_download(key, *args, **kwargs):
        downloads.append(key)
        return original_download(key, *args, **kwargs)
    backend.download = counted_download
    replay_staging, materialized = tmp_path / "replay-staging", tmp_path / "materialized"
    replay_staging.mkdir(); materialized.mkdir()
    with pytest.raises(ValueError, match="caller-supplied results root differs"):
        restore_and_finalize_batch_capsule(capsule_path=capsule_path,
            expected_capsule_sha256=capsule_hash, backend=backend, bucket="week-fixture-archive",
            archive_staging_root=replay_staging, materialization_root=materialized,
            repository_root=repository, approved_results_root=tmp_path / "wrong-root",
            maximum_part_bytes=65536)
    with pytest.raises(ValueError, match="capsule bytes differ"):
        restore_and_finalize_batch_capsule(capsule_path=capsule_path,
            expected_capsule_sha256="0" * 64, backend=backend, bucket="week-fixture-archive",
            archive_staging_root=replay_staging, materialization_root=materialized,
            repository_root=repository, approved_results_root=results_root,
            maximum_part_bytes=65536)
    assert downloads == []
    assert not any(replay_staging.iterdir()) and not any(materialized.iterdir())
    before_replay = len(downloads)
    replay = restore_and_finalize_batch_capsule(capsule_path=capsule_path,
        expected_capsule_sha256=capsule_hash, backend=backend, bucket="week-fixture-archive",
        archive_staging_root=replay_staging, materialization_root=materialized,
        repository_root=repository, approved_results_root=results_root,
        maximum_part_bytes=65536)
    assert len(downloads) - before_replay == len(backend.objects)
    assert replay["week_partial"] is True
    assert replay["comparison_eligibility"] == "ineligible_partial_provider_archive"
    assert replay["validation"]["aws"]["status"]["data_validity"] == "unavailable"
    assert replay["analysis"]["status"] == "completed"
    assert {provider: row["primary_failure"]
        for provider, row in replay["provider_failure_evidence"].items()} == {
            "azure": "azure_create_failed", "gcp": "gcp_create_failed"}
    assert replay["native_roots"]["aws"]
    restored_root = Path(replay["native_roots"]["aws"])
    assert (restored_root / "metadata/vm_a.json").read_bytes() == native_payloads["vm_a"][metadata_decl.path]
    assert (restored_root / "server-logs/sockperf.log").read_bytes() == native_payloads["vm_b"][log_decl.path]
    assert Path(replay["analysis"]["report_path"]).is_relative_to(results_root)
    final_parent = json.loads(parent_path.read_text(encoding="utf-8"))
    assert final_parent.get("aggregate_state") in {"failed", "partially_complete"}
    for provider in ("azure", "gcp"):
        ref = next(row for row in parent.child_runs if str(row.provider) == provider)
        peer = json.loads(Path(ref.manifest_path).read_text(encoding="utf-8"))
        assert peer["execution_state"] == "failed"
        assert peer["cleanup_state"] == "not_required"
