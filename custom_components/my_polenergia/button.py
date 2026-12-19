"""Button platform for My PolEnergia: an on-demand "Check now" refresh."""

from homeassistant.components.button import ButtonEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import DOMAIN
from .coordinator import PolEnergiaConfigEntry, PolEnergiaDataUpdateCoordinator
from .entity import PolEnergiaEntity
from .polenergia.data import MeasurementPoint

# A press logs in and fetches the whole account; never run two at once.
PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: HomeAssistant,
    entry: PolEnergiaConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add a refresh button per meter, including meters that appear later."""
    coordinator = entry.runtime_data
    known_ids: set[str] = set()

    @callback
    def _add_new_measurement_points() -> None:
        data = (coordinator.data or {}).get("data")
        if data is None:
            return
        new = [mp for mp in data.measurement_points if mp.id not in known_ids]
        if not new:
            return
        known_ids.update(mp.id for mp in new)
        async_add_entities(PolEnergiaRefreshButton(coordinator, mp, entry) for mp in new)

    _add_new_measurement_points()
    entry.async_on_unload(coordinator.async_add_listener(_add_new_measurement_points))


class PolEnergiaRefreshButton(PolEnergiaEntity, ButtonEntity):
    """Poll Polenergia now instead of waiting for the next (back-off) retry."""

    _attr_translation_key = "refresh"

    def __init__(
        self,
        coordinator: PolEnergiaDataUpdateCoordinator,
        measurement_point: MeasurementPoint,
        entry: PolEnergiaConfigEntry,
    ) -> None:
        """Initialise the refresh button."""
        super().__init__(coordinator, measurement_point, entry)
        self._attr_unique_id = f"{measurement_point.id}_refresh"

    @property
    def available(self) -> bool:
        """Pressable even after a failed poll — that is when it is needed most.

        Only the meter's presence on the account matters, not whether the last
        refresh succeeded (the coordinator keeps its last good data on failure).
        """
        data = (self.coordinator.data or {}).get("data")
        if data is None:
            return False
        return any(mp.id == self.measurement_point.id for mp in data.measurement_points)

    async def async_press(self) -> None:
        """Refresh now and report a failure back to the UI."""
        await self.coordinator.async_refresh()
        if not self.coordinator.last_update_success:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="manual_refresh_failed",
                translation_placeholders={"error": str(self.coordinator.last_exception)},
            ) from self.coordinator.last_exception
