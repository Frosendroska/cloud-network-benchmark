from __future__ import annotations

import hashlib
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from cloud_network_benchmark import replay_quota


def _scope(root: Path, **changes):
    value = {"user": "runner", "uid": 42, "device": "pool/campaign",
        "mountpoint": str(root), "filesystem_paths": [str(root)],
        "minimum_available_bytes": 1, "capacity_backend": "zfs",
        "zfs_dataset": "pool/campaign"}
    return value | changes


def _output(dataset="pool/campaign", mountpoint=None, available="9000", quota="0",
            refquota="0", userquota="0", userused="0", used="100",
            username_quota=None, username_used=None):
    mountpoint = mountpoint or "/mnt/data"
    rows = {"available": available, "used": used, "mountpoint": mountpoint,
        "quota": quota, "refquota": refquota, "userquota@42": userquota,
        "userused@42": userused, "userquota@runner": userquota if username_quota is None else username_quota,
        "userused@runner": userused if username_used is None else username_used}
    sources = {"available": "-", "used": "-", "mountpoint": "local", "quota": "-",
        "refquota": "-", "userquota@42": "-", "userused@42": "-",
        "userquota@runner": "-", "userused@runner": "-"}
    return "".join(f"{dataset}\t{key}\t{val}\t{sources[key]}\n" for key, val in rows.items())


def _sample(tmp_path, monkeypatch, output=None, minimum_available_bytes=1):
    scope = _scope(tmp_path, minimum_available_bytes=minimum_available_bytes)
    now = datetime(2026, 12, 2, tzinfo=timezone.utc)
    binary = tmp_path / "zfs"
    binary.write_text("#!/bin/sh\nexit 0\n")
    binary.chmod(0o700)
    monkeypatch.setattr(replay_quota, "ZFS_BINARY", binary)
    monkeypatch.setattr(replay_quota, "_current_identity", lambda: (42, 42, "runner"))
    calls = []
    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        return SimpleNamespace(returncode=0, stdout=(output or _output(mountpoint=str(tmp_path))).encode())
    receipt_dir = tmp_path / "journal"
    receipt_dir.mkdir()
    result = replay_quota.sample_replay_quota(scope_value=scope, entry_id="entry-1",
        runtime_config_sha256="a" * 64, frozen_policy={"metadata_headroom_bytes": 1,
        "projected_other_growth_bytes": 1, "reserve_bytes": 1}, filesystem_paths=[str(tmp_path)],
        receipt_directory=receipt_dir, now=lambda: now, command_runner=run)
    return scope, now, result, calls


def test_zfs_scope_requires_explicit_complete_backend():
    base = {"user": "runner", "uid": 42, "device": "dev", "mountpoint": "/tmp",
        "filesystem_paths": ["/tmp"], "minimum_available_bytes": 1}
    assert replay_quota.validate_replay_quota_scope(base) == base
    with pytest.raises(ValueError):
        replay_quota.validate_replay_quota_scope(base | {"capacity_backend": "zfs"})


def test_zfs_scope_rejects_device_that_does_not_name_dataset(tmp_path):
    with pytest.raises(ValueError, match="device must exactly name"):
        replay_quota.validate_replay_quota_scope(_scope(tmp_path, device="/dev/other"))


def test_zfs_sample_and_existing_receipt_consumer_round_trip(tmp_path, monkeypatch):
    scope, now, result, calls = _sample(tmp_path, monkeypatch,
        _output(mountpoint=str(tmp_path), available="9000", quota="8000", used="100",
            userquota="5000", userused="200"))
    payload = result["payload"]
    stat = __import__("os").statvfs(tmp_path)
    assert payload["measured_free_bytes"] == min(7900, 4800, stat.f_bavail * stat.f_frsize)
    assert payload["capacity_backend"] == "zfs"
    assert payload["property_output_sha256"] == hashlib.sha256(payload["stdout"].encode()).hexdigest()
    assert calls[0][0][:5] == [str(replay_quota.ZFS_BINARY), "get", "-Hp", "-o", "name,property,value,source"]
    loaded = replay_quota.load_replay_quota_receipt(path=Path(result["path"]),
        expected_sha256=result["sha256"], scope_value=scope, entry_id="entry-1",
        runtime_config_sha256="a" * 64, frozen_policy={"metadata_headroom_bytes": 1,
        "projected_other_growth_bytes": 1, "reserve_bytes": 1}, filesystem_paths=[str(tmp_path)], now=now)
    assert loaded == payload


def test_zfs_receipt_survives_legitimate_statvfs_drop_after_write(tmp_path, monkeypatch):
    original = replay_quota.os.statvfs
    values = iter((10000, 8000))
    monkeypatch.setattr(replay_quota.os, "statvfs", lambda _path: SimpleNamespace(
        f_bavail=next(values), f_frsize=1))
    scope, now, result, _ = _sample(tmp_path, monkeypatch,
        _output(mountpoint=str(tmp_path), available="9000", quota="0", refquota="0"))
    loaded = replay_quota.load_replay_quota_receipt(path=Path(result["path"]),
        expected_sha256=result["sha256"], scope_value=scope, entry_id="entry-1",
        runtime_config_sha256="a"*64, frozen_policy={"metadata_headroom_bytes": 1,
        "projected_other_growth_bytes": 1, "reserve_bytes": 1}, filesystem_paths=[str(tmp_path)], now=now)
    assert loaded["measured_free_bytes"] == 9000
    assert loaded["sample_statvfs_available_bytes"] == 10000
    monkeypatch.setattr(replay_quota.os, "statvfs", original)


def test_zfs_receipt_fails_closed_when_current_space_drops_below_floor(tmp_path, monkeypatch):
    values = iter((10000, 4999))
    monkeypatch.setattr(replay_quota.os, "statvfs", lambda _path: SimpleNamespace(
        f_bavail=next(values), f_frsize=1))
    scope, now, result, _ = _sample(tmp_path, monkeypatch,
        _output(mountpoint=str(tmp_path), available="9000"), minimum_available_bytes=5000)
    with pytest.raises(replay_quota.ReplayQuotaError, match="current ZFS filesystem availability"):
        replay_quota.load_replay_quota_receipt(path=Path(result["path"]),
            expected_sha256=result["sha256"], scope_value=scope, entry_id="entry-1",
            runtime_config_sha256="a"*64, frozen_policy={"metadata_headroom_bytes": 1,
            "projected_other_growth_bytes": 1, "reserve_bytes": 1}, filesystem_paths=[str(tmp_path)], now=now)


def test_zfs_contradictory_uid_and_username_quotas_fail_closed(tmp_path, monkeypatch):
    with pytest.raises(replay_quota.ReplayQuotaError, match="contradict"):
        _sample(tmp_path, monkeypatch, _output(mountpoint=str(tmp_path),
            userquota="5000", userused="200", username_quota="4000", username_used="200"))


@pytest.mark.parametrize("output", [
    _output(dataset="pool/other", mountpoint="/mnt/data"),
    _output(mountpoint="/mnt/other"),
    _output(mountpoint="/mnt/data", available="0"),
    _output(mountpoint="/mnt/data", userquota="500", userused="500"),
    "pool/campaign\tavailable\t500\tlocal\n",
    _output(mountpoint="/mnt/data").replace("\t-\n", "\tbogus\n"),
])
def test_zfs_malformed_or_exhausted_readback_fails_closed(tmp_path, monkeypatch, output):
    with pytest.raises((replay_quota.ReplayQuotaError, ValueError)):
        _sample(tmp_path, monkeypatch, output)


def test_zfs_nonzero_command_fails_closed(tmp_path, monkeypatch):
    scope = _scope(tmp_path)
    binary = tmp_path / "zfs"
    binary.write_text("#!/bin/sh\nexit 0\n")
    binary.chmod(0o700)
    monkeypatch.setattr(replay_quota, "ZFS_BINARY", binary)
    monkeypatch.setattr(replay_quota, "_current_identity", lambda: (42, 42, "runner"))
    receipt_dir = tmp_path / "journal"
    receipt_dir.mkdir()
    with pytest.raises(replay_quota.ReplayQuotaError, match="exited"):
        replay_quota.sample_replay_quota(scope_value=scope, entry_id="entry-1",
            runtime_config_sha256="a"*64, frozen_policy={"metadata_headroom_bytes": 1,
            "projected_other_growth_bytes": 1, "reserve_bytes": 1}, filesystem_paths=[str(tmp_path)],
            receipt_directory=receipt_dir, command_runner=lambda *a, **k: SimpleNamespace(returncode=1, stdout=b""))


def test_zfs_scope_change_invalidates_real_receipt(tmp_path, monkeypatch):
    scope, now, result, _ = _sample(tmp_path, monkeypatch)
    with pytest.raises(replay_quota.ReplayQuotaError):
        replay_quota.load_replay_quota_receipt(path=Path(result["path"]),
            expected_sha256=result["sha256"], scope_value=scope | {
                "device": "pool/changed", "zfs_dataset": "pool/changed"},
            entry_id="entry-1", runtime_config_sha256="a"*64, frozen_policy={
            "metadata_headroom_bytes": 1, "projected_other_growth_bytes": 1, "reserve_bytes": 1},
            filesystem_paths=[str(tmp_path)], now=now)


@pytest.mark.parametrize("scope_change,paths", [
    ({"user": "other"}, None), ({"uid": 43}, None), ({"mountpoint": "/tmp"}, None),
    ({}, ["/tmp"]),
])
def test_zfs_receipt_binds_identity_mount_and_output_paths(tmp_path, monkeypatch, scope_change, paths):
    scope, now, result, _ = _sample(tmp_path, monkeypatch)
    with pytest.raises((replay_quota.ReplayQuotaError, ValueError)):
        replay_quota.load_replay_quota_receipt(path=Path(result["path"]),
            expected_sha256=result["sha256"], scope_value=scope | scope_change, entry_id="entry-1",
            runtime_config_sha256="a"*64, frozen_policy={"metadata_headroom_bytes": 1,
            "projected_other_growth_bytes": 1, "reserve_bytes": 1},
            filesystem_paths=paths or [str(tmp_path)], now=now)


def test_zfs_receipt_rejects_stale_observation(tmp_path, monkeypatch):
    scope, now, result, _ = _sample(tmp_path, monkeypatch)
    with pytest.raises(replay_quota.ReplayQuotaError, match="15 minutes"):
        replay_quota.load_replay_quota_receipt(path=Path(result["path"]),
            expected_sha256=result["sha256"], scope_value=scope, entry_id="entry-1",
            runtime_config_sha256="a"*64, frozen_policy={"metadata_headroom_bytes": 1,
            "projected_other_growth_bytes": 1, "reserve_bytes": 1},
            filesystem_paths=[str(tmp_path)], now=now.replace(minute=16))
