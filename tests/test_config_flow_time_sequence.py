"""Tests: the config flow accepts any heating stop / target hour order.

The target hour is the next occurrence after the heating stop hour (same day or
next day). Before the fix, a stop hour before an afternoon target (08:00 → 18:00,
daytime recovery) was rejected with "invalid_time_sequence".
"""

import pytest

from custom_components.SmartHRT.config_flow import SmartHRTConfigFlow
from custom_components.SmartHRT.models import ConfigFlowDataModel


@pytest.mark.parametrize(
    ("stop", "target"),
    [
        ("23:00:00", "06:00:00"),  # night recovery (across midnight)
        ("08:00:00", "18:00:00"),  # daytime recovery (back from work)
        ("01:00:00", "10:00:00"),  # late sleeper
        ("13:00:00", "17:30:00"),  # afternoon
    ],
)
def test_any_order_is_valid(stop, target):
    assert SmartHRTConfigFlow._validate_time_sequence(None, stop, target)
    ConfigFlowDataModel(
        name="Test",
        target_hour=target,
        recoverycalc_hour=stop,
        tsp=19.0,
        sensor_interior_temperature="sensor.temperature",
        weather_entity="weather.home",
    )


def test_equal_hours_are_invalid():
    assert not SmartHRTConfigFlow._validate_time_sequence(None, "07:00:00", "07:00:00")
