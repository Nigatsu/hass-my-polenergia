"""My PolEnergia Home Assistant integration."""

from datetime import UTC, datetime, timedelta
import logging

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import async_list_statistic_ids
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_SCAN_INTERVAL, Platform
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.typing import ConfigType
import voluptuous as vol

from .const import (
    CONF_ACCOUNT_NAME,
    CONF_CUSTOMER_NUMBER,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    price_options,
)
from .coordinator import PolEnergiaConfigEntry, PolEnergiaDataUpdateCoordinator
from .polenergia.client import PolEnergiaClient

_LOGGER = logging.getLogger(__name__)

PLATFORMS = [Platform.BUTTON, Platform.SENSOR]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

SERVICE_RELOAD_STATISTICS = "reload_statistics"
SERVICE_CLEAR_STATISTICS = "clear_statistics"
CONF_FROM_DATE = "from_date"

# Unique-id suffixes of the obsolete statistics-only sensors (pre-Phase-2).
_LEGACY_STAT_SUFFIXES = ("_statistics", "_cost_statistics")

RELOAD_STATISTICS_SCHEMA = vol.Schema({
    vol.Optional(CONF_FROM_DATE): cv.string,
})

CLEAR_STATISTICS_SCHEMA = vol.Schema({})


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register domain-wide services once, independent of any config entry."""
    _register_services(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: PolEnergiaConfigEntry) -> bool:
    """Set up PolEnergia from a config entry."""
    customer_number = entry.data[CONF_CUSTOMER_NUMBER]

    scan_interval = entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
    if isinstance(scan_interval, int):
        scan_interval = timedelta(seconds=scan_interval)

    # HA-managed, integration-owned session (own cookie jar for the login flow).
    client = PolEnergiaClient(session=async_create_clientsession(hass))

    coordinator = PolEnergiaDataUpdateCoordinator(
        hass=hass,
        client=client,
        customer_number=customer_number,
        update_interval=scan_interval,
        config_entry=entry,
    )

    # Authentication happens in coordinator._async_setup; the first refresh also
    # imports historical statistics into the recorder (see import_statistics).
    await coordinator.async_config_entry_first_refresh()

    account_name = entry.data.get(CONF_ACCOUNT_NAME)
    if account_name and entry.title == f"Polenergia ({customer_number})":
        hass.config_entries.async_update_entry(entry, title=f"Polenergia ({account_name})")

    entry.runtime_data = coordinator

    _remove_legacy_stat_entities(hass, entry)

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    entry.async_on_unload(entry.add_update_listener(async_update_options))

    return True


def _remove_legacy_stat_entities(hass: HomeAssistant, entry: PolEnergiaConfigEntry) -> None:
    """Drop the obsolete statistics-only sensor entities from the registry.

    Their external statistics streams are untouched — only the dummy entities go.
    """
    registry = er.async_get(hass)
    for reg_entry in er.async_entries_for_config_entry(registry, entry.entry_id):
        if reg_entry.unique_id.endswith(_LEGACY_STAT_SUFFIXES):
            _LOGGER.info("Removing obsolete statistics entity %s", reg_entry.entity_id)
            registry.async_remove(reg_entry.entity_id)


def _register_services(hass: HomeAssistant) -> None:
    """Register the reload/clear statistics services."""

    async def handle_reload_statistics(call: ServiceCall) -> None:
        """Rebuild the statistics streams of every loaded entry."""
        from_date = _parse_from_date(call.data.get(CONF_FROM_DATE))

        for entry in _loaded_entries(hass):
            coord = entry.runtime_data
            if not (coord.data and coord.data.get("data")):
                continue
            try:
                await coord.import_statistics(
                    coord.data["data"], from_date=from_date, full_rebuild=True
                )
            except Exception as err:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="reload_failed",
                    translation_placeholders={"title": entry.title, "error": str(err)},
                ) from err
            _LOGGER.info("Reloaded statistics for %s", entry.title)

    async def handle_clear_statistics(call: ServiceCall) -> None:
        """Remove every statistics stream this integration has written."""
        statistic_ids: list[str] = []
        prefixes: list[str] = []
        for entry in _loaded_entries(hass):
            coord = entry.runtime_data
            if coord.data and coord.data.get("data"):
                for mp in coord.data["data"].measurement_points:
                    statistic_ids.append(f"{DOMAIN}:{mp.id}_energy")
                    statistic_ids.append(f"{DOMAIN}:{mp.id}_cost")
                    prefixes.append(f"{DOMAIN}:{mp.id}_")

        # Per-zone (_energy_z1, _cost_z1) and return (_return, _return_z1) streams
        # exist only for some accounts. Find them in the recorder, not by guessing.
        if prefixes:
            stored = await async_list_statistic_ids(hass, statistic_type="sum")
            statistic_ids.extend(
                meta["statistic_id"]
                for meta in stored
                if meta["statistic_id"].startswith(tuple(prefixes))
            )

        # Also wipe legacy entity_id-keyed stats from much older versions.
        registry = er.async_get(hass)
        for reg_entry in registry.entities.values():
            if reg_entry.platform != DOMAIN:
                continue
            if reg_entry.unique_id.endswith(_LEGACY_STAT_SUFFIXES):
                statistic_ids.append(reg_entry.entity_id)

        if not statistic_ids:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="no_statistics_to_clear"
            )

        statistic_ids = list(dict.fromkeys(statistic_ids))  # dedupe, keep order
        get_instance(hass).async_clear_statistics(statistic_ids)
        _LOGGER.info(
            "Cleared %d statistic streams — call reload_statistics to re-import",
            len(statistic_ids),
        )

    hass.services.async_register(
        DOMAIN, SERVICE_RELOAD_STATISTICS, handle_reload_statistics, schema=RELOAD_STATISTICS_SCHEMA
    )
    hass.services.async_register(
        DOMAIN, SERVICE_CLEAR_STATISTICS, handle_clear_statistics, schema=CLEAR_STATISTICS_SCHEMA
    )


def _parse_from_date(from_date_str: str | None) -> datetime | None:
    """Parse the optional ISO ``from_date`` service field."""
    if not from_date_str:
        return None
    try:
        from_date = datetime.fromisoformat(from_date_str)
    except ValueError as err:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="invalid_from_date",
            translation_placeholders={"from_date": from_date_str},
        ) from err
    if from_date.tzinfo is None:
        from_date = from_date.replace(tzinfo=UTC)
    return from_date


def _loaded_entries(hass: HomeAssistant) -> list[PolEnergiaConfigEntry]:
    """Loaded config entries for this domain (safe to touch runtime_data)."""
    return [
        entry
        for entry in hass.config_entries.async_entries(DOMAIN)
        if entry.state is ConfigEntryState.LOADED
    ]


async def async_unload_entry(hass: HomeAssistant, entry: PolEnergiaConfigEntry) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_config_entry_device(
    hass: HomeAssistant,
    entry: PolEnergiaConfigEntry,
    device: dr.DeviceEntry,
) -> bool:
    """Allow deleting a device whose measurement point is gone from the account.

    Stale meters are pruned automatically on refresh; this covers the case where
    the entry is not loaded, or the user wants to clean up by hand.
    """
    coordinator = getattr(entry, "runtime_data", None)
    data = (getattr(coordinator, "data", None) or {}).get("data") if coordinator else None
    if data is None:
        return True
    current = {mp.ppe for mp in data.measurement_points}
    return not any(
        identifier in current for domain, identifier in device.identifiers if domain == DOMAIN
    )


async def async_update_options(hass: HomeAssistant, entry: PolEnergiaConfigEntry) -> None:
    """Handle options update — reload entry so new scan_interval / price take effect."""
    await _async_rebuild_cost_on_price_change(entry)
    await hass.config_entries.async_reload(entry.entry_id)


async def _async_rebuild_cost_on_price_change(entry: PolEnergiaConfigEntry) -> None:
    """Recompute stored statistics when the user changed an import price.

    Cost is ``kWh x price``, and the normal refresh only appends months newer
    than the last imported one — so without this a rate change would leave every
    stored month priced at the old rate, with nothing on screen to say why.
    Energy values are identical after the rebuild; only cost moves.
    """
    coordinator = getattr(entry, "runtime_data", None)
    if coordinator is None or not (coordinator.data and coordinator.data.get("data")):
        return
    if price_options(entry.options) == coordinator.imported_prices:
        return
    try:
        await coordinator.import_statistics(coordinator.data["data"], full_rebuild=True)
    except Exception:  # a failed rebuild must never break the options flow
        _LOGGER.exception("Rebuilding cost statistics for %s failed", entry.title)
    else:
        _LOGGER.info("Rebuilt cost statistics for %s after a price change", entry.title)
