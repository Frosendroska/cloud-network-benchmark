import pytest
import hashlib
import json
from datetime import datetime, timezone
from types import SimpleNamespace

from cloud_network_benchmark.campaign_inputs import (
    ROLLING_DEC9_CALENDAR, ROLLING_DEC9_FIRST_DAY, ROLLING_DEC9_WINDOWS,
    ROLLING_DEC9_LIFETIME_CAP_SECONDS,
    _selected, _validate_rolling_dec9_calendar, _validate_week_cleanup_horizon,
)


def test_default_week_selection_stays_the_original_56_entries():
    entries = _selected({"stage": "week"})
    assert len(entries) == 56
    assert ("M-S1-D1-NIGHT", "s1") in entries
    assert ("M-S3-D1-MORNING", "s3") in entries
    assert not any("D8-" in entry_id for entry_id, _ in entries)


def test_rolling_selector_retains_52_future_entries_and_adds_only_dec9_pair():
    original = _selected({"stage": "week"})
    rolling = _selected({"stage": "week", "calendar_variant": ROLLING_DEC9_CALENDAR})
    assert len(rolling) == 56
    assert set(rolling) == (set(original) - {
        ("M-S1-D1-NIGHT", "s1"), ("M-S3-D1-NIGHT", "s3"),
        ("M-S1-D1-MORNING", "s1"), ("M-S3-D1-MORNING", "s3")}) | {
        ("M-S1-D8-NIGHT", "s1"), ("M-S3-D8-NIGHT", "s3"),
        ("M-S1-D8-MORNING", "s1"), ("M-S3-D8-MORNING", "s3")}
    with pytest.raises(ValueError, match="unsupported campaign calendar_variant"):
        _selected({"stage": "week", "calendar_variant": "arbitrary"})
    with pytest.raises(ValueError, match="unsupported campaign calendar_variant"):
        _selected({"stage": "day", "calendar_variant": ROLLING_DEC9_CALENDAR})


def test_rolling_calendar_requires_exact_dates_bands_and_reviewed_variant():
    plan = {"stage": "week", "calendar_variant": ROLLING_DEC9_CALENDAR}
    settings = {"stage_inputs": {"week": {"first_day_utc": ROLLING_DEC9_FIRST_DAY,
        "windows_utc": dict(ROLLING_DEC9_WINDOWS),
        "workflow_lifetime_cap_seconds": ROLLING_DEC9_LIFETIME_CAP_SECONDS}}}
    approval = {"fields": {"calendar_variant": ROLLING_DEC9_CALENDAR,
        "first_day_utc": "2026-12-02", "last_day_utc": "2026-12-09",
        "windows_utc": dict(ROLLING_DEC9_WINDOWS),
        "workflow_lifetime_cap_seconds": ROLLING_DEC9_LIFETIME_CAP_SECONDS}}
    _validate_rolling_dec9_calendar(plan, settings, approval, draft=False)
    wrong_date = {"stage_inputs": {"week": {"first_day_utc": "2026-12-03",
        "windows_utc": dict(ROLLING_DEC9_WINDOWS),
        "workflow_lifetime_cap_seconds": ROLLING_DEC9_LIFETIME_CAP_SECONDS}}}
    with pytest.raises(ValueError, match="requires Dec 2 UTC"):
        _validate_rolling_dec9_calendar(plan, wrong_date, approval, draft=True)
    extra_band = {"fields": {**approval["fields"], "windows_utc": {
        **ROLLING_DEC9_WINDOWS, "late": "23:00:00"}}}
    with pytest.raises(ValueError, match="study_window approval"):
        _validate_rolling_dec9_calendar(plan, settings, extra_band, draft=False)
    with pytest.raises(ValueError, match="study_window approval"):
        _validate_rolling_dec9_calendar(plan, settings, {"fields": {}}, draft=False)


def test_rolling_credential_horizon_rejects_original_dec8_expiry():
    from datetime import date

    windows = dict(ROLLING_DEC9_WINDOWS)
    selected = _selected({"stage": "week", "calendar_variant": ROLLING_DEC9_CALENDAR})
    old_last_expiry = datetime(2026, 12, 8, 18, tzinfo=timezone.utc).timestamp() + 4200
    old_expiry = datetime.fromtimestamp(old_last_expiry, timezone.utc)
    with pytest.raises(ValueError, match="remain valid through stage cleanup"):
        _validate_week_cleanup_horizon(old_expiry, date(2026, 12, 2), windows,
            selected, ROLLING_DEC9_LIFETIME_CAP_SECONDS)
    new_horizon = _validate_week_cleanup_horizon(
        datetime(2026, 12, 9, 8, tzinfo=timezone.utc), date(2026, 12, 2), windows,
        selected, ROLLING_DEC9_LIFETIME_CAP_SECONDS)
    assert new_horizon == datetime(2026, 12, 9, 7, 10, tzinfo=timezone.utc)


def test_frozen_price_source_expiring_on_dec8_cannot_authorize_rolling_cleanup(tmp_path, monkeypatch):
    from cloud_network_benchmark.week_plan_authority import (
        FROZEN_REVIEWED_WEEK_PRICE_POLICY, validate_frozen_reviewed_price_policy,
    )

    expiry = "2026-12-09T07:09:00Z"
    cost_path = tmp_path / "existing-reviewed-costs.json"
    cost_bytes = b"existing frozen cost source"
    cost_path.write_bytes(cost_bytes)
    cost_sha = hashlib.sha256(cost_bytes).hexdigest()
    price = SimpleNamespace(path=str(cost_path), sha256=cost_sha,
        checked_at=datetime(2026, 12, 1, tzinfo=timezone.utc), valid_until=datetime.fromisoformat(expiry.replace("Z", "+00:00")))
    card = SimpleNamespace(price=price, caps=SimpleNamespace(stage_eur="134.00"),
        valid_until=price.valid_until,
        fx=SimpleNamespace(valid_until=price.valid_until))
    monkeypatch.setattr("cloud_network_benchmark.admission.load_cost_inputs", lambda _path:
        SimpleNamespace(refresh_required=False, payload_sha256=cost_sha,
            prices_checked_on="2026-12-01"))
    policy = {"policy_id": FROZEN_REVIEWED_WEEK_PRICE_POLICY,
        "review_source": {"path": str(cost_path), "sha256": cost_sha},
        "cost_input_sha256": cost_sha, "reviewed_asof_date": "2026-12-01",
        "approved_case_eur": "134.00", "valid_through_utc": expiry}
    decision = {"decision": "approved", "authority_id": "existing-authority",
        "stage_id": "rolling-draft", "draft_sha256": "a" * 64,
        "financial_freshness_policy": policy, "week_financial_scope": {"case_total_eur": "133.82"}}
    decision_path = tmp_path / "existing-human-decision.json"
    decision_path.write_text(json.dumps(decision, sort_keys=True))
    authority = {"authority_id": "existing-authority", "stage_id": "rolling-draft",
        "draft_sha256": "a" * 64,
        "decision_source_path": str(decision_path),
        "decision_source_sha256": hashlib.sha256(decision_path.read_bytes()).hexdigest(),
        "financial_freshness_policy": policy,
        "week_financial_scope": decision["week_financial_scope"],
        "cost_input_sha256": cost_sha,
        "validity_utc": {"not_after_utc": expiry}}
    with pytest.raises(ValueError, match="does not cover the complete cleanup horizon"):
        validate_frozen_reviewed_price_policy(policy, authority=authority, card=card,
            now=datetime(2026, 12, 2, 10, tzinfo=timezone.utc),
            end=datetime(2026, 12, 9, 7, 10, tzinfo=timezone.utc))


def test_activation_revalidation_passes_rolling_variant_and_rejects_wrong_calendar(tmp_path, monkeypatch):
    import cloud_network_benchmark.campaign_inputs as inputs_module

    sources = []
    for name in ("config", "source-config", "runtime", "cost"):
        path = tmp_path / name
        path.write_text(name)
        sources.append({"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()})
    config, source_config, runtime, cost = sources
    prepared = {"status": "DRAFT_UNAPPROVED", "stage": "week", "stage_id": "week-draft",
        "calendar_variant": ROLLING_DEC9_CALENDAR,
        "entries": [{"entry_id": "M-S1-D1-AFTERNOON", "config_alias": "s1",
            "config_path": config["path"], "config_sha256": config["sha256"],
            "source_config_path": source_config["path"], "source_config_sha256": source_config["sha256"],
            "runtime_config_path": runtime["path"], "runtime_config_sha256": runtime["sha256"]}],
        "cost_input_path": cost["path"], "cost_input_sha256": cost["sha256"]}
    wrong_settings = {"stage_inputs": {"week": {"first_day_utc": "2026-12-03",
        "windows_utc": dict(ROLLING_DEC9_WINDOWS),
        "workflow_lifetime_cap_seconds": ROLLING_DEC9_LIFETIME_CAP_SECONDS}}}
    observed = {}

    def revalidate(plan, settings, root, **kwargs):
        observed.update(plan)
        try:
            _validate_rolling_dec9_calendar(plan, wrong_settings, {}, draft=False)
        except ValueError as exc:
            return [str(exc)]
        return []

    monkeypatch.setattr(inputs_module, "validate_stage_inputs", revalidate)
    with pytest.raises(ValueError, match="requires Dec 2 UTC"):
        inputs_module.activate_prepared_stage(prepared, {}, tmp_path, preflight=lambda **_: {})
    assert observed["calendar_variant"] == ROLLING_DEC9_CALENDAR


def test_default_activation_revalidation_omits_calendar_variant(tmp_path, monkeypatch):
    import cloud_network_benchmark.campaign_inputs as inputs_module

    refs = []
    for name in ("config", "source-config", "runtime", "cost"):
        path = tmp_path / name
        path.write_text(name)
        refs.append({"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()})
    config, source_config, runtime, cost = refs
    prepared = {"status": "DRAFT_UNAPPROVED", "stage": "week", "stage_id": "week-default-draft",
        "entries": [{"entry_id": "M-S1-D1-NIGHT", "config_alias": "s1",
            "config_path": config["path"], "config_sha256": config["sha256"],
            "source_config_path": source_config["path"], "source_config_sha256": source_config["sha256"],
            "runtime_config_path": runtime["path"], "runtime_config_sha256": runtime["sha256"]}],
        "cost_input_path": cost["path"], "cost_input_sha256": cost["sha256"]}
    observed = {}

    def revalidate(plan, settings, root, **kwargs):
        observed.update(plan)
        return ["offline test stop"]

    monkeypatch.setattr(inputs_module, "validate_stage_inputs", revalidate)
    with pytest.raises(ValueError, match="offline test stop"):
        inputs_module.activate_prepared_stage(prepared, {}, tmp_path, preflight=lambda **_: {})
    assert "calendar_variant" not in observed
