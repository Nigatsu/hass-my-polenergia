"""Data update coordinator for PolEnergia integration."""

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
import logging
from typing import Any

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    get_last_statistics,
    statistics_during_period,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME, UnitOfEnergy
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import (
    CONF_IMPORT_PRICE,
    CONNECTION_RETRY_INITIAL,
    CONNECTION_RETRY_MAX_DOUBLINGS,
    CURRENCY_PLN,
    DEFAULT_IMPORT_PRICE,
    DOMAIN,
    ISSUE_IMPORT_PRICE_UNSET,
    ISSUE_NO_READINGS,
    import_price_key,
    price_options,
)
from .polenergia.client import PolEnergiaClient
from .polenergia.data import EnergyReading, MeasurementPoint, PolEnergiaData
from .polenergia.errors import (
    PolEnergiaAPIError,
    PolEnergiaAuthorizationError,
    PolEnergiaConnectionError,
    PolEnergiaNoDataError,
)
from .polenergia.tariffs import (
    DIRECTION_EXPORT,
    DIRECTION_IMPORT,
    zone_count,
    zone_display_name,
)

_LOGGER = logging.getLogger(__name__)


def _is_month_marker(row: Mapping[str, Any]) -> bool:
    """Whether a stored row is a zero-delta current-month marker.

    Markers sit at 00:00 UTC on the 1st. Real readings never do: they are dated
    at Warsaw midnight, which is 22:00 or 23:00 UTC.
    """
    start = datetime.fromtimestamp(float(row["start"]), tz=UTC)
    return (
        not row.get("state")
        and start.day == 1
        and start.hour == 0
        and start.minute == 0
    )


def _no_measurement_points() -> UpdateFailed:
    """The account currently lists no active meter: a state, not a crash."""
    return UpdateFailed(translation_domain=DOMAIN, translation_key="no_measurement_points")


def _month_starts(after: datetime, until: datetime) -> list[datetime]:
    """UTC month starts in ``(after, until]``."""
    starts: list[datetime] = []
    year, month = after.year, after.month
    while True:
        month += 1
        if month > 12:
            year, month = year + 1, 1
        start = datetime(year, month, 1, tzinfo=UTC)
        if start > until:
            return starts
        starts.append(start)

type PolEnergiaConfigEntry = ConfigEntry[PolEnergiaDataUpdateCoordinator]

# When resuming, re-fetch a little over two months so a freshly published month
# (and any late correction to the previous one) is always covered.
_RESUME_LOOKBACK = timedelta(days=95)
# Fallback history window when the account has no agreement start date.
_FALLBACK_HISTORY = timedelta(days=730)
# Lower bound for "every stored point before X" queries; predates any Polenergia data.
_STATISTICS_EPOCH = datetime(2000, 1, 1, tzinfo=UTC)


class PolEnergiaDataUpdateCoordinator(DataUpdateCoordinator[dict[str, PolEnergiaData]]):
    """Class to manage fetching PolEnergia data from the API."""

    # Narrower than the base class's optional entry: this coordinator is only
    # ever built from an entry, and every helper below relies on it.
    config_entry: "PolEnergiaConfigEntry"

    def __init__(
        self,
        hass: HomeAssistant,
        client: PolEnergiaClient,
        customer_number: str,
        update_interval: timedelta,
        config_entry: ConfigEntry,
    ) -> None:
        """Set up the coordinator for one Polenergia customer account."""
        self.client = client
        self.customer_number = customer_number
        # Zone slugs actually seen in readings, per measurement point id. Read by
        # the options flow to decide how many price fields to render. Kept on the
        # coordinator rather than written to the config entry, because calling
        # async_update_entry during a refresh causes a reload loop.
        self.zones_seen: dict[str, list[str]] = {}
        # Prices the cost statistics currently in the recorder were computed
        # with. Compared on an options update: cost is kWh x price, so a rate
        # change only reaches the dashboard if the stored months are rebuilt.
        self.imported_prices: dict[str, float] = price_options(config_entry.options)
        # Consecutive polls that failed because Polenergia was unreachable;
        # drives the retry back-off in _connection_failed.
        self.connection_failures = 0

        super().__init__(
            hass,
            _LOGGER,
            name="Polenergia",
            update_interval=update_interval,
            config_entry=config_entry,
        )

    async def _async_setup(self) -> None:
        """One-time authentication before the first refresh.

        ``DataUpdateCoordinator`` calls this once. Raising ``ConfigEntryAuthFailed``
        starts the reauth flow; raising ``UpdateFailed`` here is converted by HA into
        ``ConfigEntryNotReady`` (retried later).
        """
        username = self.config_entry.data[CONF_USERNAME]
        password = self.config_entry.data.get(CONF_PASSWORD)

        if not password:
            raise ConfigEntryAuthFailed(
                translation_domain=DOMAIN, translation_key="no_password"
            )

        try:
            # Token kept in client memory only — re-auth on each HA restart.
            authenticated = await self.client.authenticate(username, password)
            if not authenticated:
                raise ConfigEntryAuthFailed(
                    translation_domain=DOMAIN, translation_key="invalid_auth"
                )
            _LOGGER.info("Authenticated %s", username)
        except PolEnergiaAuthorizationError as err:
            raise ConfigEntryAuthFailed(
                translation_domain=DOMAIN, translation_key="invalid_auth"
            ) from err
        except PolEnergiaConnectionError as err:
            raise self._connection_failed(err) from err
        except PolEnergiaAPIError as err:
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="api_error",
                translation_placeholders={"error": str(err)},
            ) from err

    def _connection_failed(self, err: Exception) -> UpdateFailed:
        """An ``UpdateFailed`` for an unreachable Polenergia, with back-off.

        The retry waits 1 h, then doubles per consecutive failure, never longer
        than the scan interval. ``retry_after`` only applies to scheduled
        refreshes; during setup HA's own ``ConfigEntryNotReady`` back-off
        (5 s doubling, capped at 10 min) is used instead.
        """
        doublings = min(self.connection_failures, CONNECTION_RETRY_MAX_DOUBLINGS)
        self.connection_failures += 1
        retry = CONNECTION_RETRY_INITIAL * 2**doublings
        if self.update_interval is not None:
            retry = min(retry, self.update_interval)
        _LOGGER.info(
            "Polenergia unreachable (%s); retrying in %d min",
            err,
            retry.total_seconds() // 60,
        )
        return UpdateFailed(
            translation_domain=DOMAIN,
            translation_key="cannot_connect",
            translation_placeholders={"error": str(err)},
            retry_after=retry.total_seconds(),
        )

    async def _async_update_data(self) -> dict[str, PolEnergiaData]:
        """Fetch data from API endpoint and refresh recorder statistics."""
        try:
            data = await self.client.get_all_data(customer_number=self.customer_number)
        except PolEnergiaAuthorizationError as err:
            data = await self._refetch_after_reauth(err)
        except PolEnergiaConnectionError as err:
            raise self._connection_failed(err) from err
        except PolEnergiaNoDataError as err:
            raise _no_measurement_points() from err
        except PolEnergiaAPIError as err:
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="api_error",
                translation_placeholders={"error": str(err)},
            ) from err
        except Exception as err:
            _LOGGER.exception("Unexpected error fetching data")
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="unknown_error",
                translation_placeholders={"error": str(err)},
            ) from err

        # Statistics import must never break the data refresh — sensors still
        # update even if the recorder write fails.
        try:
            await self.import_statistics(data)
        except Exception:
            _LOGGER.exception("Statistics import failed (sensor data still updated)")

        self._async_remove_stale_devices(data)
        self._async_update_repair_issues(data)
        self.connection_failures = 0

        return {"data": data}

    # ------------------------------------------------------------------ #
    # Device + repair lifecycle                                          #
    # ------------------------------------------------------------------ #

    def _async_remove_stale_devices(self, data: PolEnergiaData) -> None:
        """Detach devices for measurement points the account no longer has.

        Devices are keyed by PPE. A meter dropped from the contract would
        otherwise keep its device and entities forever.
        """
        current = {mp.ppe for mp in data.measurement_points}
        if not current:
            return  # never prune on an empty payload — that is a fetch problem

        registry = dr.async_get(self.hass)
        for device in dr.async_entries_for_config_entry(
            registry, self.config_entry.entry_id
        ):
            ppes = {ident for domain, ident in device.identifiers if domain == DOMAIN}
            if ppes and not ppes & current:
                _LOGGER.info("Removing device for measurement point no longer on the account")
                registry.async_update_device(
                    device.id, remove_config_entry_id=self.config_entry.entry_id
                )

    def _async_update_repair_issues(self, data: PolEnergiaData) -> None:
        """Raise/clear the repair issues the user can actually act on."""
        options = self.config_entry.options
        price_set = any(
            options.get(import_price_key(zone)) is not None
            for zone in (None, "z1", "z2", "z3")
        )
        issue_id = f"{ISSUE_IMPORT_PRICE_UNSET}_{self.config_entry.entry_id}"
        if price_set:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
        else:
            # Cost statistics are computed from this rate, so until it is set
            # every PLN figure on the Energy Dashboard is the placeholder.
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=ISSUE_IMPORT_PRICE_UNSET,
                translation_placeholders={
                    "title": self.config_entry.title,
                    "price": f"{DEFAULT_IMPORT_PRICE:.2f}",
                },
            )

        for mp in data.measurement_points:
            mp_issue_id = f"{ISSUE_NO_READINGS}_{mp.id}"
            if data.readings.get(mp.id):
                ir.async_delete_issue(self.hass, DOMAIN, mp_issue_id)
            else:
                ir.async_create_issue(
                    self.hass,
                    DOMAIN,
                    mp_issue_id,
                    is_fixable=False,
                    severity=ir.IssueSeverity.WARNING,
                    translation_key=ISSUE_NO_READINGS,
                    translation_placeholders={"name": mp.display_name},
                )

    async def _refetch_after_reauth(self, original_err: Exception) -> PolEnergiaData:
        """Handle an expired token: re-login once, then refetch.

        Token expiry is expected (the token lives in client memory only). If the
        re-login fails on credentials, surface a reauth flow rather than failing
        forever.
        """
        # Expected on virtually every scheduled refresh: the OAuth scope has no
        # offline_access, so there is no refresh token and the short-lived access
        # token is always stale by the time the next poll runs.
        _LOGGER.debug(
            "Access token expired during data fetch (expected — no offline_access "
            "scope is granted); re-authenticating"
        )

        username = self.config_entry.data[CONF_USERNAME]
        password = self.config_entry.data[CONF_PASSWORD]

        try:
            authenticated = await self.client.authenticate(username, password)
        except PolEnergiaAuthorizationError as reauth_err:
            _LOGGER.warning("Re-authentication failed for %s", username)
            raise ConfigEntryAuthFailed(
                translation_domain=DOMAIN, translation_key="reauth_failed"
            ) from reauth_err
        except PolEnergiaConnectionError as conn_err:
            raise self._connection_failed(conn_err) from conn_err
        except PolEnergiaAPIError as api_err:
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="api_error",
                translation_placeholders={"error": str(api_err)},
            ) from api_err

        if not authenticated:
            _LOGGER.warning("Re-authentication failed for %s", username)
            raise ConfigEntryAuthFailed(
                translation_domain=DOMAIN, translation_key="reauth_failed"
            ) from original_err

        _LOGGER.debug("Re-authenticated successfully")

        try:
            return await self.client.get_all_data(customer_number=self.customer_number)
        except PolEnergiaConnectionError as conn_err:
            raise self._connection_failed(conn_err) from conn_err
        except PolEnergiaNoDataError as no_data_err:
            raise _no_measurement_points() from no_data_err
        except PolEnergiaAPIError as api_err:
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="api_error",
                translation_placeholders={"error": str(api_err)},
            ) from api_err

    # ------------------------------------------------------------------ #
    # Statistics import (Energy Dashboard)                               #
    # ------------------------------------------------------------------ #

    def _price(self, zone: str | None = None) -> float:
        """Price for a tariff zone, falling back to the single configured rate.

        A multi-zone user who has not set per-zone prices still gets a correct
        energy stream and a blended-rate cost, rather than an error.
        """
        options = self.config_entry.options
        if zone:
            zone_price = options.get(f"{CONF_IMPORT_PRICE}_{zone}")
            if zone_price is not None:
                return float(zone_price)
        return float(options.get(CONF_IMPORT_PRICE, DEFAULT_IMPORT_PRICE))

    def tariff_zone_count(self, measurement_points: list[MeasurementPoint]) -> int:
        """Zone count for the account: what the data shows, else what the tariff implies."""
        seen = {zone for zones in self.zones_seen.values() for zone in zones}
        if seen:
            return max(len(seen), 1)
        counts = [zone_count(mp.tariff) for mp in measurement_points if mp.tariff]
        return max(counts) if counts else 1

    async def _last_stat_sum(self, statistic_id: str) -> tuple[float, float] | None:
        """Return (sum, start_timestamp) of the last *real* point, or None if empty.

        A trailing zero-delta current-month marker (see
        ``_append_current_month_anchor``) is skipped. Resuming from the marker
        would drop any month published after it was written. Example: a reading
        dated Nov 30 that appears on Dec 5, after a Dec 1 marker was stored, would
        otherwise be ignored forever.
        """
        rows = await get_instance(self.hass).async_add_executor_job(
            get_last_statistics, self.hass, 2, statistic_id, True, {"sum", "state"}
        )
        stream = (rows or {}).get(statistic_id) or []
        if not stream:
            return None
        row = stream[0]  # newest first
        if len(stream) > 1 and _is_month_marker(row):
            row = stream[1]
        return float(row["sum"] or 0.0), float(row["start"])

    async def _resume(
        self, statistic_id: str, full_rebuild: bool, rebuild_from: datetime | None
    ) -> tuple[float, float | None]:
        """Starting (sum, last_ts) for one stream; points at or before last_ts are kept."""
        if not full_rebuild:
            last = await self._last_stat_sum(statistic_id)
            return last if last is not None else (0.0, None)
        if rebuild_from is None:
            return 0.0, None
        # Keep everything before rebuild_from and continue its sum; rewrite the rest.
        return await self._sum_before(statistic_id, rebuild_from), rebuild_from.timestamp() - 1

    async def _sum_before(self, statistic_id: str, before: datetime) -> float:
        """Cumulative sum of the last stored point that starts before ``before``."""
        rows = await get_instance(self.hass).async_add_executor_job(
            statistics_during_period,
            self.hass,
            _STATISTICS_EPOCH,
            before,
            {statistic_id},
            "hour",
            None,
            {"sum"},
        )
        stream = (rows or {}).get(statistic_id) or []
        return float(stream[-1]["sum"] or 0.0) if stream else 0.0

    async def _async_ensure_logged_in(self) -> None:
        """Log in again if the in-memory access token has expired.

        The statistics services and the price-change rebuild call the API outside
        a coordinator refresh. With a 24 h scan interval, the ~30 min token is
        almost always gone by then. Polenergia errors propagate to the caller.
        """
        if self.client.is_authenticated:
            return
        _LOGGER.debug("Access token expired before a statistics fetch; logging in")
        if not await self.client.authenticate(
            self.config_entry.data[CONF_USERNAME], self.config_entry.data[CONF_PASSWORD]
        ):
            raise PolEnergiaAuthorizationError("Login rejected")

    async def import_statistics(
        self,
        data: PolEnergiaData,
        *,
        from_date: datetime | None = None,
        full_rebuild: bool = False,
    ) -> None:
        """Convert monthly readings to external statistics and push to recorder.

        Runs on every refresh. For each measurement point it resumes from the last
        imported month (``get_last_statistics``) and only appends newer months, so a
        freshly published month reaches the Energy Dashboard without any service call.

        ``full_rebuild`` (used by the reload service) ignores stored statistics and
        recomputes them from the earliest agreement date, starting from zero. With
        a ``from_date`` it recomputes only from that date: sums continue from the
        last stored point before it, so the series has no negative step there.
        """
        measurement_points = data.measurement_points
        if not measurement_points:
            return

        single_meter = len(measurement_points) == 1

        # The fetch window is decided from the always-present total energy stream;
        # per-zone streams are discovered from the readings and resumed
        # individually in _import_measurement_point.
        earliest_seen: float | None = None
        any_missing = full_rebuild

        if not full_rebuild:
            for mp in measurement_points:
                energy_last = await self._last_stat_sum(f"{DOMAIN}:{mp.id}_energy")
                if energy_last is None:
                    any_missing = True  # new/first-run meter needs full history
                    continue
                _energy_sum, last_ts = energy_last
                earliest_seen = last_ts if earliest_seen is None else min(earliest_seen, last_ts)

        # If every meter already has stats, resume from the recent window;
        # otherwise fetch full history so a first-run meter is backfilled.
        resume_from = None if any_missing else earliest_seen
        fetch_from = await self._resolve_fetch_from(from_date, resume_from)
        if data.fetched_from is not None and fetch_from >= data.fetched_from:
            # The refresh that produced ``data`` already downloaded this window.
            # Usual for a resume: no second readings call per poll.
            readings = [r for r in data.fetched_readings if r.period_anchor >= fetch_from]
        else:
            await self._async_ensure_logged_in()
            readings = await self.client.get_readings(from_date=fetch_from, to_date=None)
        if not readings:
            _LOGGER.debug("No readings returned from %s — nothing to import", fetch_from)
            return

        rebuild_from = from_date if full_rebuild else None
        for mp in measurement_points:
            await self._import_measurement_point(
                mp,
                readings,
                single_meter,
                full_rebuild=full_rebuild,
                rebuild_from=rebuild_from,
            )

    async def _resolve_fetch_from(
        self,
        from_date: datetime | None,
        resume_from: float | None,
    ) -> datetime:
        """Decide the lower bound for the readings query."""
        if from_date is not None:
            return from_date
        # Resume: refetch a couple of months back from the oldest stored point.
        if resume_from is not None:
            return datetime.fromtimestamp(resume_from, tz=UTC) - _RESUME_LOOKBACK
        # First run / full rebuild with no explicit date: go back to the start.
        earliest = await self.client.get_earliest_agreement_date(self.customer_number)
        if earliest:
            return earliest
        _LOGGER.warning("No agreement date for %s — using 2-year fallback", self.config_entry.title)
        return datetime.now(tz=UTC) - _FALLBACK_HISTORY

    async def _import_measurement_point(
        self,
        mp: MeasurementPoint,
        readings: list[EnergyReading],
        single_meter: bool,
        *,
        full_rebuild: bool,
        rebuild_from: datetime | None = None,
    ) -> None:
        """Build and write every statistics stream for one measurement point.

        Always writes the total energy + cost streams. When the API supplies a
        zone dimension, per-zone energy + cost streams are written alongside the
        total (never instead of it, so existing history keeps working). Export
        rows go to a separate return stream and are never mixed into consumption.
        """
        mp_readings = [r for r in readings if r.measurement_point_id == mp.id]
        if not mp_readings and single_meter:
            # API omits the id on single-meter accounts — attribute all readings.
            mp_readings = list(readings)
        if not mp_readings:
            return

        mp_readings.sort(key=lambda r: r.period_anchor)

        imports = [r for r in mp_readings if r.direction == DIRECTION_IMPORT]
        exports = [r for r in mp_readings if r.direction == DIRECTION_EXPORT]

        zones = sorted({r.zone for r in imports if r.zone is not None})
        self.zones_seen[mp.id] = zones

        # Total import: sum the zones of each period back together.
        totals = self._sum_by_period(imports)
        await self._write_energy_and_cost(
            mp, None, totals, full_rebuild=full_rebuild, rebuild_from=rebuild_from
        )

        for zone in zones:
            per_zone = self._sum_by_period([r for r in imports if r.zone == zone])
            await self._write_energy_and_cost(
                mp, zone, per_zone, full_rebuild=full_rebuild, rebuild_from=rebuild_from
            )

        if exports:
            await self._write_return(
                mp,
                None,
                self._sum_by_period(exports),
                full_rebuild=full_rebuild,
                rebuild_from=rebuild_from,
            )
            for zone in sorted({r.zone for r in exports if r.zone is not None}):
                per_zone = self._sum_by_period([r for r in exports if r.zone == zone])
                await self._write_return(
                    mp, zone, per_zone, full_rebuild=full_rebuild, rebuild_from=rebuild_from
                )

    @staticmethod
    def _sum_by_period(readings: list[EnergyReading]) -> list[tuple[datetime, float]]:
        """Collapse readings to one (period_anchor, kWh) pair per period, in order."""
        totals: dict[datetime, float] = {}
        for reading in readings:
            anchor = reading.period_anchor
            totals[anchor] = totals.get(anchor, 0.0) + reading.value
        return sorted(totals.items())

    async def _write_energy_and_cost(
        self,
        mp: MeasurementPoint,
        zone: str | None,
        periods: list[tuple[datetime, float]],
        *,
        full_rebuild: bool,
        rebuild_from: datetime | None = None,
    ) -> None:
        """Write the energy + cost pair for one zone (or the account total)."""
        if not periods:
            return

        suffix = f"_{zone}" if zone else ""
        energy_id = f"{DOMAIN}:{mp.id}_energy{suffix}"
        cost_id = f"{DOMAIN}:{mp.id}_cost{suffix}"
        price = self._price(zone)

        energy_sum, last_ts = await self._resume(energy_id, full_rebuild, rebuild_from)
        cost_sum, _ = await self._resume(cost_id, full_rebuild, rebuild_from)

        energy_stats = self._cumulative(
            periods, energy_sum, last_ts, rewrite_markers=full_rebuild
        )
        if not energy_stats:
            return  # nothing new for this stream
        cost_stats = self._cumulative(
            periods, cost_sum, last_ts, factor=price, rewrite_markers=full_rebuild
        )
        energy_sum = energy_stats[-1]["sum"] or 0.0
        cost_sum = cost_stats[-1]["sum"] or 0.0

        label = zone_display_name(zone)
        energy_name = f"{mp.display_name} Energy" + (f" ({label})" if label else "")
        cost_name = f"{mp.display_name} Cost" + (f" ({label})" if label else "")

        self._add_external(energy_id, "energy", energy_name, energy_stats)
        self._add_external(cost_id, "cost", cost_name, cost_stats)

        _LOGGER.info(
            "Imported %d new points for %s%s (total %.1f kWh, %.2f PLN @ %.4f PLN/kWh)",
            len(energy_stats),
            mp.id,
            f" zone {label}" if label else "",
            energy_sum,
            cost_sum,
            price,
        )

    async def _write_return(
        self,
        mp: MeasurementPoint,
        zone: str | None,
        periods: list[tuple[datetime, float]],
        *,
        full_rebuild: bool,
        rebuild_from: datetime | None = None,
    ) -> None:
        """Write the energy-returned-to-grid stream for a prosumer meter."""
        if not periods:
            return

        suffix = f"_{zone}" if zone else ""
        return_id = f"{DOMAIN}:{mp.id}_return{suffix}"

        return_sum, last_ts = await self._resume(return_id, full_rebuild, rebuild_from)
        stats = self._cumulative(periods, return_sum, last_ts, rewrite_markers=full_rebuild)
        if not stats:
            return

        label = zone_display_name(zone)
        name = f"{mp.display_name} Returned" + (f" ({label})" if label else "")
        self._add_external(return_id, "energy", name, stats)

    @staticmethod
    def _cumulative(
        periods: list[tuple[datetime, float]],
        base_sum: float,
        last_ts: float | None,
        *,
        factor: float = 1.0,
        rewrite_markers: bool = False,
    ) -> list[StatisticData]:
        """Build the points newer than ``last_ts``, with zero-delta month markers.

        Each value is clamped with ``max(0, ...)`` so a correction row never drives
        the sum backwards, then multiplied by ``factor`` (the price, for cost).

        When resuming, a marker is rewritten at every month start after the
        first new reading, up to now. An earlier import may have stored a marker
        there, and a late month inserted before it would otherwise leave the
        marker's stale, lower sum behind it: a negative step on the dashboard.
        In the usual monthly flow that is just the current month's marker. A full
        rebuild (``rewrite_markers``) does the same from its first reading, so no
        marker computed with an old price or an old baseline survives it.
        """
        new = [
            (anchor, max(0.0, value) * factor)
            for anchor, value in periods
            if last_ts is None or anchor.timestamp() > last_ts
        ]
        if not new:
            return []

        now = datetime.now(tz=UTC)
        current_month_start = datetime(now.year, now.month, 1, tzinfo=UTC)
        if last_ts is None and not rewrite_markers:
            # First run: only the current month needs a marker, and only if it
            # falls after the last real point.
            last_new = max(anchor for anchor, _ in new)
            markers = [current_month_start] if last_new < current_month_start else []
        else:
            first_new = min(anchor for anchor, _ in new)
            markers = _month_starts(first_new, current_month_start)

        real_starts = {anchor for anchor, _ in new}
        points = sorted(
            new + [(marker, 0.0) for marker in markers if marker not in real_starts],
            key=lambda point: point[0],
        )
        stats: list[StatisticData] = []
        running = base_sum
        for start, state in points:
            running += state
            stats.append(StatisticData(start=start, state=state, sum=running))
        return stats

    def _add_external(
        self,
        statistic_id: str,
        kind: str,
        name: str,
        stats: list[StatisticData],
    ) -> None:
        """Write one external statistics stream (energy or cost)."""
        unit: str
        unit_class: str | None
        if kind == "energy":
            unit = UnitOfEnergy.KILO_WATT_HOUR
            unit_class = "energy"
        else:
            unit = CURRENCY_PLN
            unit_class = None  # PLN has no HA unit converter

        metadata = StatisticMetaData(
            source=DOMAIN,
            statistic_id=statistic_id,
            name=name,
            unit_of_measurement=unit,
            unit_class=unit_class,
            has_sum=True,
            mean_type=StatisticMeanType.NONE,
        )
        async_add_external_statistics(self.hass, metadata, stats)
