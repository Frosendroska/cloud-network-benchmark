import pytest

from cloud_network_benchmark.campaign_inputs import _allowance


def _settings(cap=None):
    week = {
        "allowance": {
            "registration_seconds": 10,
            "provision_seconds": 10,
            "readiness_seconds": 10,
            "stabilization_seconds": 60,
            "measurement_seconds": 300,
            "measurement_shutdown_seconds": 60,
            "retrieval_seconds": 10,
            "cleanup_seconds": 10,
            "source_id": "synthetic-measured-week-allowance",
            "provider_leads_seconds": {"aws": 1000},
        }
    }
    if cap is not None:
        week["workflow_lifetime_cap_seconds"] = cap
    return {"stage_inputs": {"week": week}}


def test_week_lifetime_cap_default_stays_1200_and_explicit_input_is_opt_in():
    with pytest.raises(ValueError, match="registered 1200s cap"):
        _allowance(_settings(), "week", ["aws"], entry_id="M-S1-D1-06")
    allowance = _allowance(_settings(1500), "week", ["aws"], entry_id="M-S1-D1-06")
    assert sum(allowance[field] for field in (
        "registration_seconds", "provision_seconds", "readiness_seconds",
        "stabilization_seconds", "measurement_seconds", "measurement_shutdown_seconds",
        "retrieval_seconds", "cleanup_seconds")) + 1000 <= 1500


@pytest.mark.parametrize("cap", [True, 1199, 21601, "1800"])
def test_week_lifetime_cap_rejects_non_integer_or_out_of_range_input(cap):
    with pytest.raises(ValueError, match="workflow_lifetime_cap_seconds"):
        _allowance(_settings(cap), "week", ["aws"], entry_id="M-S1-D1-06")
