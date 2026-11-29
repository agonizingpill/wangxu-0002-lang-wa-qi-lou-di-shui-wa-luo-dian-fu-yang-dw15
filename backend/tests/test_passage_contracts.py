"""Pydantic contract validation for forecast submissions and channel setup."""
from datetime import datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

from domain.contracts import ChannelCreate, ForecastRevision, ForecastSlot

UTC = timezone.utc
NOW = datetime.now(UTC)


def make_slot(start, end, rain_low=10, rain_high=90, wind_low=-2, wind_high=2):
    return ForecastSlot(
        starts_at=start, ends_at=end,
        rain_low_mm_h=rain_low, rain_high_mm_h=rain_high,
        wind_low_m_s=wind_low, wind_high_m_s=wind_high,
    )


def test_slot_must_end_after_it_starts():
    with pytest.raises(ValidationError):
        make_slot(NOW, NOW - timedelta(hours=1))


def test_rain_interval_cannot_be_inverted():
    with pytest.raises(ValidationError):
        make_slot(NOW, NOW + timedelta(hours=1), rain_low=90, rain_high=10)


def test_wind_interval_cannot_be_inverted():
    with pytest.raises(ValidationError):
        make_slot(NOW, NOW + timedelta(hours=1), wind_low=2, wind_high=-5)


def test_overlapping_slots_are_rejected():
    with pytest.raises(ValidationError):
        ForecastRevision(slots=[
            make_slot(NOW, NOW + timedelta(hours=2)),
            make_slot(NOW + timedelta(hours=1), NOW + timedelta(hours=3)),
        ])


def test_non_overlapping_ordered_slots_are_accepted():
    form = ForecastRevision(slots=[
        make_slot(NOW, NOW + timedelta(hours=2)),
        make_slot(NOW + timedelta(hours=2), NOW + timedelta(hours=4)),
    ])
    assert len(form.slots) == 2


def test_revision_requires_at_least_one_slot():
    with pytest.raises(ValidationError):
        ForecastRevision(slots=[])


def test_forecast_rejects_unknown_fields():
    with pytest.raises(ValidationError):
        ForecastRevision(slots=[make_slot(NOW, NOW + timedelta(hours=1))], unexpected=1)


def test_channel_slope_is_bounded_to_curve_domain():
    base = dict(channel_code="MKT-1", span_id=1, calibration_id=1)
    assert ChannelCreate(**base, slope_deg=26).slope_deg == 26
    with pytest.raises(ValidationError):
        ChannelCreate(**base, slope_deg=2)
    with pytest.raises(ValidationError):
        ChannelCreate(**base, slope_deg=41)


def test_channel_code_pattern():
    with pytest.raises(ValidationError):
        ChannelCreate(channel_code="lowercase", span_id=1, calibration_id=1, slope_deg=20)
