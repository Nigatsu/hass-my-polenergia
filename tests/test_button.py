"""Button platform: the on-demand "Check now" refresh."""

from unittest.mock import AsyncMock, patch

from homeassistant.components.button import DOMAIN as BUTTON_DOMAIN
from homeassistant.components.button import SERVICE_PRESS
from homeassistant.const import ATTR_ENTITY_ID, STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
import pytest

from custom_components.my_polenergia.polenergia.errors import PolEnergiaConnectionError

from .conftest import make_data, make_measurement_point

_IMPORT_STATS = (
    "custom_components.my_polenergia.coordinator"
    ".PolEnergiaDataUpdateCoordinator.import_statistics"
)


@pytest.fixture(autouse=True)
def _no_statistics():
    """Keep the recorder out of every refresh in this module."""
    with patch(_IMPORT_STATS, new=AsyncMock()):
        yield


async def _setup(hass: HomeAssistant, entry) -> None:
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


def _button_id(hass: HomeAssistant, mp_id: str = "mp1") -> str:
    entity_id = er.async_get(hass).async_get_entity_id(
        "button", "my_polenergia", f"{mp_id}_refresh"
    )
    assert entity_id is not None
    return entity_id


async def _press(hass: HomeAssistant, entity_id: str) -> None:
    await hass.services.async_call(
        BUTTON_DOMAIN, SERVICE_PRESS, {ATTR_ENTITY_ID: entity_id}, blocking=True
    )


async def test_press_refreshes(hass: HomeAssistant, mock_client, mock_config_entry) -> None:
    """Pressing the button polls Polenergia once more."""
    await _setup(hass, mock_config_entry)
    calls = mock_client.get_all_data.await_count

    await _press(hass, _button_id(hass))

    assert mock_client.get_all_data.await_count == calls + 1


async def test_button_stays_pressable_after_failed_poll(
    hass: HomeAssistant, mock_client, mock_config_entry
) -> None:
    """When Polenergia is down the sensors go unavailable but the button does not."""
    await _setup(hass, mock_config_entry)
    coordinator = mock_config_entry.runtime_data
    good = mock_client.get_all_data.return_value
    mock_client.get_all_data.side_effect = PolEnergiaConnectionError("down")
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    sensor_id = er.async_get(hass).async_get_entity_id("sensor", "my_polenergia", "mp1_reading")
    assert hass.states.get(sensor_id).state == STATE_UNAVAILABLE
    button_id = _button_id(hass)
    assert hass.states.get(button_id).state != STATE_UNAVAILABLE

    # Still down: the press reports why.
    with pytest.raises(HomeAssistantError) as exc_info:
        await _press(hass, button_id)
    assert exc_info.value.translation_key == "manual_refresh_failed"
    assert coordinator.connection_failures == 2

    # Back up: the press succeeds and resets the back-off.
    mock_client.get_all_data.side_effect = None
    mock_client.get_all_data.return_value = good
    await _press(hass, button_id)
    await hass.async_block_till_done()
    assert coordinator.connection_failures == 0
    assert hass.states.get(sensor_id).state != STATE_UNAVAILABLE


async def test_button_availability_follows_meter_presence(
    hass: HomeAssistant, mock_client, mock_config_entry
) -> None:
    """Unavailable once its meter left the account, or with no data at all."""
    await _setup(hass, mock_config_entry)
    entity = next(
        e
        for platform in hass.data["entity_platform"]["my_polenergia"]
        if platform.domain == "button"
        for e in platform.entities.values()
    )
    assert entity.available is True

    entity.coordinator.data = {"data": make_data([make_measurement_point("other")])}
    assert entity.available is False

    entity.coordinator.data = None
    assert entity.available is False
