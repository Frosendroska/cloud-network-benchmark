from __future__ import annotations

import copy
from pathlib import Path

import jsonschema
import pytest
import yaml
from pydantic import ValidationError

from cloud_network_benchmark.campaign_inputs import _allowance
from cloud_network_benchmark.contracts.admission import (
    AdmissionRequirements,
    ReservationRequest,
)
from cloud_network_benchmark.contracts.campaign import CampaignConfiguration
from cloud_network_benchmark.contracts.common import Evidence, ExperimentMode, Scenario
from cloud_network_benchmark.validation_profiles import PROFILE_SPECS


ROOT = Path(__file__).parents[2]
PROFILE = "diagnostic_day_26h_v1"
PROVIDERS = {"aws", "azure", "gcp"}


def _day_config() -> dict:
    return yaml.safe_load((ROOT / "configs/experiments/exp-001-diagnostic-day.yaml").read_text())


def _profile_config() -> dict:
    data = _day_config()
    data["admission"].update(workflow_profile=PROFILE, lifetime_cap_seconds=93600)
    return data


def test_opt_in_day_profile_has_one_fixed_bounded_vector_and_legacy_default():
    spec = PROFILE_SPECS[PROFILE]
    assert spec["stage"] == "day"
    assert spec["mode"] == "diagnostic_day"
    assert spec["cap_seconds"] == 93600
    assert spec["barrier_seconds"] == 60
    assert spec["provider_registration_seconds"] == 300
    assert spec["allowance"] == {
        "registration_seconds": 900,
        "provision_seconds": 900,
        "readiness_seconds": 600,
        "stabilization_seconds": 60,
        "measurement_seconds": 86430,
        "measurement_shutdown_seconds": 15,
        "retrieval_seconds": 1800,
        "cleanup_seconds": 660,
        "provider_leads_seconds": {"aws": 360, "azure": 120, "gcp": 30},
    }
    assert sum(spec["allowance"][name] for name in (
        "registration_seconds", "provision_seconds", "readiness_seconds",
        "stabilization_seconds", "measurement_seconds", "measurement_shutdown_seconds",
        "retrieval_seconds", "cleanup_seconds")) + spec["barrier_seconds"] + 360 == 91785
    assert AdmissionRequirements.expected_for(
        ExperimentMode.DIAGNOSTIC_DAY, Scenario.SAME_ZONE)["lifetime_cap_seconds"] == 87600
    assert AdmissionRequirements.expected_for(
        ExperimentMode.DIAGNOSTIC_DAY, Scenario.SAME_ZONE)["requires_schedule"] is True
    assert _day_config()["admission"]["lifetime_cap_seconds"] == 87600


def test_day_profile_campaign_and_generated_schema_enforce_exact_scope_and_schedule():
    data = _profile_config()
    campaign = CampaignConfiguration.model_validate(data)
    schema = jsonschema.Draft202012Validator(CampaignConfiguration.model_json_schema())
    schema.validate(campaign.model_dump(mode="json"))

    mutations = (
        ("cap", lambda row: row.update(lifetime_cap_seconds=87600)),
        ("config", lambda row: row.update(config_id="exp-001-multi")),
        ("experiment", lambda row: row.update(experiment_id="EXP-002")),
        ("context", lambda row: row.update(context="replacement")),
        ("mode", lambda row: row.update(mode="short_study")),
        ("scenario", lambda row: row.update(scenario="cross_zone")),
        ("provider_scope", lambda row: row.update(selected_providers=["aws", "azure"])),
        ("schedule", lambda row: row["admission"].update(requires_schedule=False)),
    )
    for name, mutate in mutations:
        bad = copy.deepcopy(data)
        mutate(bad)
        with pytest.raises((ValueError, ValidationError)):
            CampaignConfiguration.model_validate(bad)
        try:
            schema.validate(bad)
        except jsonschema.ValidationError:
            pass
        else:
            pytest.fail(f"generated campaign schema accepted invalid {name} mutation")


def test_day_profile_reservation_contract_is_schema_aligned_and_wrong_caps_reject():
    request_data = {
        "schema_version": 2,
        "campaign_id": "day-profile-campaign",
        "config_id": "exp-001-day",
        "schedule_entry_id": Evidence[str](value="day-profile-row"),
        "selected_providers": ["aws", "azure", "gcp"],
        "mode": ExperimentMode.DIAGNOSTIC_DAY,
        "priority": "P0",
        "lifetime_cap_seconds": 93600,
        "workflow_profile": PROFILE,
        "experiment_id": "EXP-001",
        "context": "standard",
        "scenario": Scenario.SAME_ZONE,
        "config_sha256": "a" * 64,
        "resolved_sha256": "b" * 64,
        "estimated_cost_usd": Evidence[float](value=1.0),
        "source_path": "day-cost-input.json",
        "source_sha256": "c" * 64,
        "incurred_cost_usd": Evidence[float](unavailable_reason="synthetic"),
        "active_reserved_usd": Evidence[float](unavailable_reason="synthetic"),
        "outstanding_cleanup": False,
    }
    request = ReservationRequest.model_validate(request_data)
    jsonschema.Draft202012Validator(ReservationRequest.model_json_schema()).validate(
        request.model_dump(mode="json"))
    with pytest.raises((ValueError, ValidationError)):
        ReservationRequest.model_validate({**request_data, "lifetime_cap_seconds": 87600})
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.Draft202012Validator(ReservationRequest.model_json_schema()).validate(
            {**request.model_dump(mode="json"), "lifetime_cap_seconds": 87600})


def test_day_profile_allowance_is_fixed_and_unprofiled_legacy_cap_rejects_full_vector():
    settings = {"stage_inputs": {"day": {"workflow_profile": PROFILE}}}
    allowance = _allowance(settings, "day", PROVIDERS)
    assert allowance["measurement_seconds"] == 86430
    assert allowance["measurement_shutdown_seconds"] == 15
    assert allowance["cleanup_seconds"] == 660
    assert allowance["provider_leads_seconds"] == {"aws": 360, "azure": 120, "gcp": 30}

    changed = {"stage_inputs": {"day": {"workflow_profile": PROFILE, "allowance": {
        **allowance, "cleanup_seconds": 659}}}}
    with pytest.raises(ValueError, match="requires its complete fixed stage vector"):
        _allowance(changed, "day", PROVIDERS)

    legacy_allowance = {
        **PROFILE_SPECS[PROFILE]["allowance"],
        "measurement_seconds": 86430,
        "source_id": "synthetic-only",
    }
    legacy = {"stage_inputs": {"day": {"allowance": legacy_allowance}}}
    with pytest.raises(ValueError, match="exceeds registered 87600s cap"):
        _allowance(legacy, "day", PROVIDERS)
