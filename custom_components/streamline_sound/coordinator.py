"""Data update coordinator for the Streamline SOUND integration."""

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
import logging
from typing import Any, override

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .api import (
    SoundAuthError,
    SoundClient,
    SoundError,
)
from .const import (
    CONF_KEY_SCOPE,
    DOMAIN,
    SCOPE_NONE,
    SCOPE_OWNER,
    STARTED_TOLERANCE,
    STATS_MAX_AGE,
    STATS_RETRY_AFTER,
    STATS_WARMING,
    UPDATE_INTERVAL,
)
from .library import Library

_LOGGER = logging.getLogger(__name__)

type SoundConfigEntry = ConfigEntry[SoundCoordinator]


@dataclass(frozen=True, slots=True, kw_only=True)
class SoundData:
    """What is known about a SOUND server after a round of reads.

    Only values that mean something are kept, never a timestamp of the read
    itself: two rounds that found the same server compare equal, and Home
    Assistant then writes no new states.
    """

    online: bool = False
    version: str | None = None
    problems: tuple[str, ...] = ()
    database: str | None = None
    dlna: str | None = None
    tracks: int | None = None
    albums: int | None = None
    artists: int | None = None
    library_size: int | None = None
    library_duration: float | None = None
    last_scan: datetime | None = None
    started: datetime | None = None
    scan_running: bool | None = None


def _as_int(value: Any) -> int | None:
    """Return a whole, non-negative number, or None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(value) if value >= 0 else None


class SoundCoordinator(DataUpdateCoordinator[SoundData]):
    """Read one SOUND server once a minute."""

    config_entry: SoundConfigEntry

    def __init__(
        self, hass: HomeAssistant, config_entry: SoundConfigEntry, client: SoundClient
    ) -> None:
        """Initialize the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name=DOMAIN,
            update_interval=UPDATE_INTERVAL,
            always_update=False,
        )
        self.client = client
        self.library = Library(client, config_entry.entry_id)
        self.key_scope: str = config_entry.data.get(CONF_KEY_SCOPE, SCOPE_NONE)
        # The last `/health` answer as SOUND sent it, for diagnostics only.
        self.last_health: dict[str, Any] | None = None
        self._generation: int | None = None
        self._stats_generation: int | None = None
        self._stats_read_at: datetime | None = None
        self._stats_retry_at: datetime | None = None

    @override
    async def _async_update_data(self) -> SoundData:
        """Read the server.

        An unreachable server is a result, not a failure: the Online sensor
        reports it, and the other entities become unavailable through it.
        Only a refused key raises, which starts reauthentication.
        """
        previous = self.data if self.data is not None else SoundData()
        try:
            health = await self.client.get_health()
        except SoundError as err:
            if previous.online or self.data is None:
                _LOGGER.info("SOUND at %s is unavailable: %s", self.client.base_url, err)
            return replace(previous, online=False, scan_running=None)

        if self.data is not None and not previous.online:
            _LOGGER.info("SOUND at %s is back", self.client.base_url)
        self.last_health = health
        now = dt_util.utcnow()
        data = replace(previous, online=True, **self._from_health(health, previous, now))
        data = replace(data, **await self._read_generation(previous))
        if self.key_scope != SCOPE_NONE:
            data = replace(data, **await self._read_stats(data, now))
        scan_running: bool | None = None
        if self.key_scope == SCOPE_OWNER:
            scan_running = await self._read_scan_running()
        return replace(data, scan_running=scan_running)

    def _from_health(
        self, health: dict[str, Any], previous: SoundData, now: datetime
    ) -> dict[str, Any]:
        """Take the values this integration shows out of a `/health` answer."""
        services = health.get("services") or {}
        library = health.get("library") or {}
        degraded = health.get("degraded")
        problems = (
            tuple(sorted(str(item) for item in degraded)) if isinstance(degraded, list) else ()
        )
        version = health.get("version")
        database = services.get("database")
        dlna = services.get("dlna")

        started = previous.started
        uptime = health.get("uptime")
        if isinstance(uptime, (int, float)) and not isinstance(uptime, bool):
            candidate = (now - timedelta(seconds=uptime)).replace(microsecond=0)
            if started is None or abs(candidate - started) > STARTED_TOLERANCE:
                started = candidate

        values: dict[str, Any] = {
            # SOUND leaves the version out for a caller it does not trust
            # with it. Keep the one already known in that case.
            "version": version if isinstance(version, str) else previous.version,
            "problems": problems,
            "database": database if isinstance(database, str) else None,
            "dlna": dlna if isinstance(dlna, str) else None,
            "started": started,
        }
        # `/health` reports 0 tracks while its counts are warming. The counts
        # read with a key are better when there are any.
        tracks = _as_int(library.get("tracks"))
        if self._stats_read_at is None and tracks is not None and STATS_WARMING not in problems:
            values["tracks"] = tracks
        return values

    async def _read_generation(self, previous: SoundData) -> dict[str, Any]:
        """Read the scan counter. A failure keeps what was known."""
        try:
            payload = await self.client.get_generation()
        except SoundError as err:
            _LOGGER.debug("Could not read the scan counter: %s", err)
            return {}
        self._generation = _as_int(payload.get("libraryGeneration"))
        completed = payload.get("lastScanCompletedAt")
        if (
            isinstance(completed, (int, float))
            and not isinstance(completed, bool)
            and completed > 0
        ):
            return {"last_scan": dt_util.utc_from_timestamp(completed / 1000)}
        return {"last_scan": previous.last_scan if completed is not None else None}

    def _stats_are_due(self, data: SoundData, now: datetime) -> bool:
        """Whether to ask for the library counts in this round."""
        if STATS_WARMING in data.problems:
            return False
        if self._stats_retry_at is not None and now < self._stats_retry_at:
            return False
        if self._stats_read_at is None:
            return True
        if self._generation != self._stats_generation:
            return True
        return now - self._stats_read_at >= STATS_MAX_AGE

    async def _read_stats(self, data: SoundData, now: datetime) -> dict[str, Any]:
        """Read the library counts when they are due."""
        if not self._stats_are_due(data, now):
            return {}
        try:
            stats = await self.client.get_library_stats()
        except SoundAuthError as err:
            raise ConfigEntryAuthFailed(
                translation_domain=DOMAIN, translation_key="key_refused"
            ) from err
        except SoundError as err:
            _LOGGER.debug("Could not read the library counts: %s", err)
            self._stats_retry_at = now + STATS_RETRY_AFTER
            return {}
        self._stats_retry_at = None
        self._stats_read_at = now
        self._stats_generation = self._generation
        duration = stats.get("totalDuration")
        return {
            "tracks": _as_int(stats.get("totalTracks")),
            "albums": _as_int(stats.get("totalAlbums")),
            "artists": _as_int(stats.get("totalArtists")),
            "library_size": _as_int(stats.get("totalSize")),
            "library_duration": (
                float(duration)
                if isinstance(duration, (int, float))
                and not isinstance(duration, bool)
                and duration >= 0
                else None
            ),
        }

    async def _read_scan_running(self) -> bool | None:
        """Read whether a scan is running. Only the owner key may."""
        try:
            status = await self.client.get_scan_status()
        except SoundAuthError as err:
            raise ConfigEntryAuthFailed(
                translation_domain=DOMAIN, translation_key="key_refused"
            ) from err
        except SoundError:
            # A limited key is refused here (403), and a failed read is not
            # worth more than an unknown state.
            return None
        running = status.get("scanInProgress")
        return running if isinstance(running, bool) else None
