from decimal import Decimal

import pytest

from cloud_network_benchmark.admission import _week_additive_funding, _week_funding_with_rounding


def test_week_funding_tops_up_only_shortfall_and_preserves_surplus():
    buckets = {"primary": "100", "replacements": "0", "tax": "0",
        "uncertainty": "25", "optional": "0"}
    funded, incremental, remaining = _week_additive_funding(
        {"primary": "40", "uncertainty": "30"}, buckets)
    assert funded["primary"] == Decimal("100")
    assert funded["uncertainty"] == Decimal("30")
    assert incremental["primary"] == Decimal("60")
    assert incremental["uncertainty"] == Decimal("0")
    assert sum(remaining.values(), Decimal(0)) == Decimal("5")

    excess, no_increment, surplus = _week_additive_funding(
        {"primary": "150", "uncertainty": "30"}, buckets)
    assert excess["primary"] == Decimal("150")
    assert no_increment["primary"] == Decimal("0")
    assert sum(surplus.values(), Decimal(0)) == Decimal("55")


@pytest.mark.parametrize("bad", ["NaN", "Infinity", "-0.01"])
def test_week_funding_rejects_nonfinite_or_negative_values(bad):
    with pytest.raises(ValueError):
        _week_additive_funding({"primary": "0"}, {"primary": bad})


def test_week_funding_rejects_unknown_buckets():
    with pytest.raises(ValueError, match="unsupported funding bucket"):
        _week_additive_funding({"primary": "0", "day": "1"}, {"primary": "1"})


def test_week_funding_assigns_only_f11_provider_rounding_residue_to_primary():
    raw = {"primary": "96.14499189707182743326623136",
        "uncertainty": "28.84349756912154822997986948"}
    adjusted = _week_funding_with_rounding(raw, "124.9976")
    assert adjusted == {"primary": Decimal("96.1541"), "uncertainty": Decimal("28.8435")}
    assert sum(adjusted.values(), Decimal(0)) == Decimal("124.9976")


def test_week_funding_rejects_nonprimary_buckets_above_rounded_provider_total():
    with pytest.raises(ValueError, match="non-primary buckets exceed"):
        _week_funding_with_rounding({"primary": "0.1", "uncertainty": "1.0001"}, "1.0000")
