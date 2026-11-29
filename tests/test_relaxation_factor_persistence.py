"""Tests: the relaxation factor survives a Home Assistant restart.

Before the fix, ``relaxation_factor`` was missing from ``_PERSISTENT_FIELDS`` and its
setter did not save: after each restart the value set by the user went back to
DEFAULT_RELAXATION_FACTOR (2.0).
"""

from datetime import time as dt_time

from custom_components.SmartHRT.const import DEFAULT_RELAXATION_FACTOR
from custom_components.SmartHRT.data_model import SmartHRTData


def test_relaxation_factor_is_persistent_field():
    assert "relaxation_factor" in SmartHRTData._PERSISTENT_FIELDS


def test_relaxation_factor_survives_save_restore():
    data = SmartHRTData(
        name="Test",
        tsp=21.0,
        target_hour=dt_time(6, 0),
        recoverycalc_hour=dt_time(23, 0),
        relaxation_factor=1.0,
    )
    assert data.relaxation_factor != DEFAULT_RELAXATION_FACTOR

    # Restart: defaults come from a fresh instance, stored values override them
    defaults = SmartHRTData(
        name="Test",
        tsp=21.0,
        target_hour=dt_time(6, 0),
        recoverycalc_hour=dt_time(23, 0),
    )
    restored = SmartHRTData.from_dict(data.as_dict(), defaults=defaults)

    assert restored.relaxation_factor == 1.0


def test_new_instance_starts_with_default_relaxation_factor():
    """A SmartHRT instance created by the user starts at DEFAULT_RELAXATION_FACTOR (2.0)."""
    data = SmartHRTData(
        name="Test",
        tsp=21.0,
        target_hour=dt_time(6, 0),
        recoverycalc_hour=dt_time(23, 0),
    )
    assert data.relaxation_factor == DEFAULT_RELAXATION_FACTOR == 2.0


def test_store_without_relaxation_factor_falls_back_to_default():
    """Stores saved before this fix have no relaxation_factor key: default 2.0 is used."""
    defaults = SmartHRTData(
        name="Test",
        tsp=21.0,
        target_hour=dt_time(6, 0),
        recoverycalc_hour=dt_time(23, 0),
    )
    stored = defaults.as_dict()
    stored.pop("relaxation_factor")
    restored = SmartHRTData.from_dict(stored, defaults=defaults)
    assert restored.relaxation_factor == DEFAULT_RELAXATION_FACTOR
