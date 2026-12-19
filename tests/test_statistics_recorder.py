"""End-to-end statistics import against a real (in-memory) recorder."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

from homeassistant.components.recorder import Recorder
from homeassistant.components.recorder.statistics import statistics_during_period
from homeassistant.core import HomeAssistant
import pytest
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)

from custom_components.my_polenergia.coordinator import PolEnergiaDataUpdateCoordinator

from .conftest import CUSTOMER_NUMBER, make_data, make_measurement_point, make_reading

_ENERGY = "my_polenergia:mp1_energy"


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(recorder_mock: Recorder, enable_custom_integrations):
    """Override conftest's autouse fixture so the recorder is set up before hass."""
    return


def _reading(year: int, month: int, day: int, value: float):
    """A reading dated at Warsaw midnight (CET = 23:00 UTC the day before)."""
    reading = make_reading(year, month, value)
    reading.timestamp = datetime(year, month, day, tzinfo=UTC) - timedelta(hours=1)
    return reading


async def test_late_month_survives_a_stored_marker(
    recorder_mock: Recorder, hass: HomeAssistant, mock_client, mock_config_entry, freezer
) -> None:
    """Install on Dec 2 before November is published; November arrives on Dec 5."""
    mock_config_entry.add_to_hass(hass)
    coord = PolEnergiaDataUpdateCoordinator(
        hass=hass,
        client=mock_client,
        customer_number=CUSTOMER_NUMBER,
        update_interval=timedelta(hours=24),
        config_entry=mock_config_entry,
    )
    mock_client.get_earliest_agreement_date = AsyncMock(
        return_value=datetime(2026, 1, 1, tzinfo=UTC)
    )
    data = make_data([make_measurement_point("mp1")])
    september = _reading(2026, 9, 30, 70.0)
    october = _reading(2026, 10, 31, 80.0)
    november = _reading(2026, 11, 30, 90.0)

    freezer.move_to("2026-12-02 12:00:00+00:00")
    mock_client.get_readings.return_value = [september, october]
    await coord.import_statistics(data)
    await async_wait_recording_done(hass)

    freezer.move_to("2026-12-05 12:00:00+00:00")
    mock_client.get_readings.return_value = [september, october, november]
    await coord.import_statistics(data)
    await async_wait_recording_done(hass)

    stats = await recorder_mock.async_add_executor_job(
        statistics_during_period,
        hass,
        datetime(2026, 9, 1, tzinfo=UTC),
        None,
        {_ENERGY},
        "hour",
        None,
        {"state", "sum"},
    )
    points = [
        (datetime.fromtimestamp(row["start"], tz=UTC), row["state"], row["sum"])
        for row in stats[_ENERGY]
    ]
    assert points == [
        (september.timestamp, 70.0, 70.0),
        (october.timestamp, 80.0, 150.0),
        (november.timestamp, 90.0, 240.0),
        # The Dec 1 marker stored on Dec 2 was rewritten with November included.
        (datetime(2026, 12, 1, tzinfo=UTC), 0.0, 240.0),
    ]


def _coordinator(hass: HomeAssistant, mock_client, entry) -> PolEnergiaDataUpdateCoordinator:
    entry.add_to_hass(hass)
    mock_client.get_earliest_agreement_date = AsyncMock(
        return_value=datetime(2026, 1, 1, tzinfo=UTC)
    )
    return PolEnergiaDataUpdateCoordinator(
        hass=hass,
        client=mock_client,
        customer_number=CUSTOMER_NUMBER,
        update_interval=timedelta(hours=24),
        config_entry=entry,
    )


async def _points(recorder: Recorder, hass: HomeAssistant, statistic_id: str) -> list:
    stats = await recorder.async_add_executor_job(
        statistics_during_period,
        hass,
        datetime(2026, 1, 1, tzinfo=UTC),
        None,
        {statistic_id},
        "hour",
        None,
        {"state", "sum"},
    )
    return [
        (datetime.fromtimestamp(row["start"], tz=UTC), round(row["state"], 4), round(row["sum"], 4))
        for row in stats[statistic_id]
    ]


def _assert_consistent(points: list) -> None:
    """Sums never step backwards and each sum is the previous sum plus its state."""
    for (_, _, prev_sum), (start, state, total) in zip(points, points[1:], strict=False):
        assert total == round(prev_sum + state, 4), start


async def _monthly_imports(coord, mock_client, hass, freezer, data, readings) -> None:
    """Import each month on the 2nd of the following month, as a live install would."""
    for i, reading in enumerate(readings):
        poll_day = (reading.timestamp + timedelta(days=2)).replace(hour=12)
        freezer.move_to(poll_day.isoformat())
        mock_client.get_readings.return_value = readings[: i + 1]
        await coord.import_statistics(data)
        await async_wait_recording_done(hass)


async def test_rebuild_from_date_continues_the_earlier_sum(
    recorder_mock: Recorder, hass: HomeAssistant, mock_client, mock_config_entry, freezer
) -> None:
    """reload_statistics(from_date) keeps sums continuous across from_date."""
    coord = _coordinator(hass, mock_client, mock_config_entry)
    data = make_data([make_measurement_point("mp1")])
    readings = [
        _reading(2026, 9, 30, 70.0),
        _reading(2026, 10, 31, 80.0),
        _reading(2026, 11, 30, 90.0),
    ]
    await _monthly_imports(coord, mock_client, hass, freezer, data, readings)
    before = await _points(recorder_mock, hass, _ENERGY)

    freezer.move_to("2026-12-10 12:00:00+00:00")
    mock_client.get_readings.return_value = readings[1:]  # API honours from_date
    await coord.import_statistics(
        data, from_date=datetime(2026, 10, 1, tzinfo=UTC), full_rebuild=True
    )
    await async_wait_recording_done(hass)

    after = await _points(recorder_mock, hass, _ENERGY)
    assert after == before  # same energy, so nothing may move
    assert after[-1][2] == 240.0
    _assert_consistent(after)


async def test_price_rebuild_rewrites_old_markers(
    recorder_mock: Recorder, hass: HomeAssistant, mock_client, mock_config_entry, freezer
) -> None:
    """A full rebuild leaves no marker carrying a sum computed at the old price."""
    coord = _coordinator(hass, mock_client, mock_config_entry)
    data = make_data([make_measurement_point("mp1")])
    readings = [
        _reading(2026, 9, 30, 70.0),
        _reading(2026, 10, 31, 80.0),
        _reading(2026, 11, 30, 90.0),
    ]
    await _monthly_imports(coord, mock_client, hass, freezer, data, readings)

    hass.config_entries.async_update_entry(mock_config_entry, options={"import_price": 2.0})
    freezer.move_to("2026-12-10 12:00:00+00:00")
    mock_client.get_readings.return_value = readings
    await coord.import_statistics(data, full_rebuild=True)
    await async_wait_recording_done(hass)

    cost = await _points(recorder_mock, hass, "my_polenergia:mp1_cost")
    _assert_consistent(cost)
    assert cost[-1][2] == 480.0  # (70 + 80 + 90) x 2.0
