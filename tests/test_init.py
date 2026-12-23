"""Tests for setup, the coordinator and the entities."""

from datetime import timedelta
from typing import Any

from freezegun.api import FrozenDateTimeFactory
from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntryState
from homeassistant.const import STATE_OFF, STATE_ON, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er
import pytest
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed

from custom_components.streamline_sound.const import (
    DOMAIN,
    SCOPE_LIMITED,
    SCOPE_NONE,
    SCOPE_OWNER,
)

from .conftest import SoundServer, entity_id, load, state_of

MINUTE = timedelta(seconds=61)


async def _tick(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, delta: timedelta = MINUTE
) -> None:
    """Let the next poll happen."""
    freezer.tick(delta)
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


def _keys(hass: HomeAssistant, entry: MockConfigEntry) -> set[str]:
    """Return the keys of the entities an entry created."""
    prefix = f"{entry.entry_id}_"
    return {
        item.unique_id.removeprefix(prefix)
        for item in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
    }


async def test_load_and_unload(hass: HomeAssistant, setup_entry: Any) -> None:
    """An entry loads and unloads."""
    entry = await setup_entry(SCOPE_OWNER)
    assert entry.state is ConfigEntryState.LOADED
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.NOT_LOADED


@pytest.mark.parametrize(
    ("scope", "expected"),
    [
        (
            SCOPE_NONE,
            {"online", "problem", "tracks", "last_scan", "version", "started", "dlna", "player"},
        ),
        (
            SCOPE_LIMITED,
            {
                "online",
                "problem",
                "tracks",
                "albums",
                "artists",
                "library_size",
                "library_duration",
                "last_scan",
                "version",
                "started",
                "dlna",
                "player",
            },
        ),
        (
            SCOPE_OWNER,
            {
                "online",
                "problem",
                "scan_running",
                "tracks",
                "albums",
                "artists",
                "library_size",
                "library_duration",
                "last_scan",
                "version",
                "started",
                "dlna",
                "player",
            },
        ),
    ],
)
async def test_entities_follow_what_the_key_may_read(
    hass: HomeAssistant, setup_entry: Any, sound: SoundServer, scope: str, expected: set[str]
) -> None:
    """Only the entities SOUND will answer for are created, and nothing is refused."""
    entry = await setup_entry(scope)
    assert _keys(hass, entry) == expected
    asked = {url.raw_path for url, _ in sound.calls()}
    if scope == SCOPE_NONE:
        assert asked == {"/health", "/api/library/generation"}
        assert all("x-api-key" not in headers for _, headers in sound.calls())
    elif scope == SCOPE_LIMITED:
        assert asked == {"/health", "/api/library/generation", "/api/library/stats"}
    else:
        assert asked == {"/health", "/api/library/generation", "/api/library/stats", "/scan/status"}


async def test_states_with_the_owner_key(hass: HomeAssistant, setup_entry: Any) -> None:
    """The sensors show what the server reported."""
    entry = await setup_entry(SCOPE_OWNER)
    assert state_of(hass, entry, "binary_sensor", "online") == STATE_ON
    assert state_of(hass, entry, "binary_sensor", "problem") == STATE_OFF
    assert state_of(hass, entry, "binary_sensor", "scan_running") == STATE_OFF
    # The counts read with the key win over the one in /health.
    assert state_of(hass, entry, "sensor", "tracks") == "1240"
    assert state_of(hass, entry, "sensor", "albums") == "78"
    assert state_of(hass, entry, "sensor", "artists") == "56"
    assert state_of(hass, entry, "sensor", "version") == "1.4.67"
    assert state_of(hass, entry, "sensor", "last_scan") == "2025-12-22T10:40:00+00:00"
    # 45678901234 bytes and 345600 seconds, in the units Home Assistant suggests.
    assert float(state_of(hass, entry, "sensor", "library_size")) == pytest.approx(45.68, abs=0.01)
    assert float(state_of(hass, entry, "sensor", "library_duration")) == pytest.approx(4.0)
    # DLNA is off by default: it only matters to people who use it.
    registry = er.async_get(hass)
    assert registry.async_get(entity_id(hass, entry, "sensor", "dlna")).disabled_by is not None


async def test_states_without_a_key(hass: HomeAssistant, setup_entry: Any) -> None:
    """Without a key the track count comes from /health."""
    entry = await setup_entry(SCOPE_NONE)
    assert state_of(hass, entry, "binary_sensor", "online") == STATE_ON
    assert state_of(hass, entry, "sensor", "tracks") == "1234"
    assert state_of(hass, entry, "sensor", "albums") is None


async def test_device(
    hass: HomeAssistant, setup_entry: Any, sound: SoundServer, freezer: FrozenDateTimeFactory
) -> None:
    """One device per server, and its version follows the server's."""
    entry = await setup_entry(SCOPE_OWNER)
    registry = dr.async_get(hass)
    device = registry.async_get_device_by_identifier((DOMAIN, entry.entry_id), entry.entry_id)
    assert device.manufacturer == "Streamline"
    assert device.model == "SOUND"
    assert device.sw_version == "1.4.67"
    assert device.entry_type is dr.DeviceEntryType.SERVICE

    sound.patch("/health", version="1.4.68")
    await _tick(hass, freezer)
    assert registry.async_get(device.id).sw_version == "1.4.68"
    assert state_of(hass, entry, "sensor", "version") == "1.4.68"


async def test_server_down_at_setup(
    hass: HomeAssistant, setup_entry: Any, sound: SoundServer, freezer: FrozenDateTimeFactory
) -> None:
    """A server that is down still loads, and reports itself down."""
    sound.down = True
    entry = await setup_entry(SCOPE_OWNER)
    assert entry.state is ConfigEntryState.LOADED
    assert state_of(hass, entry, "binary_sensor", "online") == STATE_OFF
    assert state_of(hass, entry, "sensor", "tracks") == STATE_UNAVAILABLE
    assert state_of(hass, entry, "binary_sensor", "problem") == STATE_UNAVAILABLE

    sound.down = False
    await _tick(hass, freezer)
    assert state_of(hass, entry, "binary_sensor", "online") == STATE_ON
    assert state_of(hass, entry, "sensor", "tracks") == "1240"


async def test_server_goes_down_and_comes_back(
    hass: HomeAssistant, setup_entry: Any, sound: SoundServer, freezer: FrozenDateTimeFactory
) -> None:
    """Going down turns Connection off and the rest unavailable, and back."""
    entry = await setup_entry(SCOPE_OWNER)
    sound.down = True
    await _tick(hass, freezer)
    assert state_of(hass, entry, "binary_sensor", "online") == STATE_OFF
    assert state_of(hass, entry, "sensor", "albums") == STATE_UNAVAILABLE
    assert state_of(hass, entry, "binary_sensor", "scan_running") == STATE_UNAVAILABLE

    sound.down = False
    await _tick(hass, freezer)
    assert state_of(hass, entry, "binary_sensor", "online") == STATE_ON
    assert state_of(hass, entry, "sensor", "albums") == "78"


async def test_problem_sensor(
    hass: HomeAssistant, setup_entry: Any, sound: SoundServer, freezer: FrozenDateTimeFactory
) -> None:
    """Anything SOUND lists as degraded, or a database error, is a problem."""
    entry = await setup_entry(SCOPE_NONE)
    problem = entity_id(hass, entry, "binary_sensor", "problem")
    assert hass.states.get(problem).attributes["problems"] == []

    sound.patch("/health", degraded=["sharp:unavailable", "dlna:unreachable"])
    await _tick(hass, freezer)
    assert hass.states.get(problem).state == STATE_ON
    assert hass.states.get(problem).attributes["problems"] == [
        "dlna:unreachable",
        "sharp:unavailable",
    ]

    health = load("health")
    health["services"]["database"] = "error"
    sound.route("/health", "open", health)
    await _tick(hass, freezer)
    assert hass.states.get(problem).state == STATE_ON
    assert hass.states.get(problem).attributes["problems"] == ["database:error"]


async def test_scan_running(
    hass: HomeAssistant, setup_entry: Any, sound: SoundServer, freezer: FrozenDateTimeFactory
) -> None:
    """The scan sensor follows the server, and is unknown when the read fails."""
    entry = await setup_entry(SCOPE_OWNER)
    sound.patch("/scan/status", scanInProgress=True)
    await _tick(hass, freezer)
    assert state_of(hass, entry, "binary_sensor", "scan_running") == STATE_ON

    sound.route("/scan/status", "owner", (500, {"error": "broken"}))
    await _tick(hass, freezer)
    assert state_of(hass, entry, "binary_sensor", "scan_running") == STATE_UNKNOWN


async def test_counts_are_read_only_when_the_scan_counter_moves(
    hass: HomeAssistant, setup_entry: Any, sound: SoundServer, freezer: FrozenDateTimeFactory
) -> None:
    """The library counts cost SOUND a cache read, so they are not polled."""
    entry = await setup_entry(SCOPE_LIMITED)
    assert sound.count("/api/library/stats") == 1
    for _ in range(5):
        await _tick(hass, freezer)
    assert sound.count("/health") == 6
    assert sound.count("/api/library/stats") == 1

    sound.patch("/api/library/generation", libraryGeneration=8, lastScanCompletedAt=1766486400000)
    sound.patch("/api/library/stats", totalTracks=1300)
    await _tick(hass, freezer)
    assert sound.count("/api/library/stats") == 2
    assert state_of(hass, entry, "sensor", "tracks") == "1300"
    assert state_of(hass, entry, "sensor", "last_scan") == "2025-12-23T10:40:00+00:00"

    await _tick(hass, freezer, timedelta(hours=6, seconds=1))
    assert sound.count("/api/library/stats") == 3


async def test_counts_wait_while_the_server_warms_up(
    hass: HomeAssistant, setup_entry: Any, sound: SoundServer, freezer: FrozenDateTimeFactory
) -> None:
    """While SOUND says its counts are warming, they are not asked for."""
    sound.patch("/health", degraded=["stats:warming"], library={"tracks": 0, "lastScanPath": None})
    entry = await setup_entry(SCOPE_OWNER)
    assert sound.count("/api/library/stats") == 0
    assert state_of(hass, entry, "sensor", "tracks") == STATE_UNKNOWN

    sound.patch("/health", degraded=[], library={"tracks": 1234, "lastScanPath": None})
    await _tick(hass, freezer)
    assert sound.count("/api/library/stats") == 1
    assert state_of(hass, entry, "sensor", "tracks") == "1240"


async def test_a_failed_count_read_is_not_retried_every_minute(
    hass: HomeAssistant, setup_entry: Any, sound: SoundServer, freezer: FrozenDateTimeFactory
) -> None:
    """After a failure the counts are left alone for ten minutes."""
    sound.route("/api/library/stats", "playback", TimeoutError())
    entry = await setup_entry(SCOPE_OWNER)
    assert sound.count("/api/library/stats") == 1
    # Until the counts arrive, the number in /health is shown.
    assert state_of(hass, entry, "sensor", "tracks") == "1234"
    for _ in range(5):
        await _tick(hass, freezer)
    assert sound.count("/api/library/stats") == 1

    sound.route("/api/library/stats", "playback", load("library_stats"))
    await _tick(hass, freezer, timedelta(minutes=5))
    assert sound.count("/api/library/stats") == 2
    assert state_of(hass, entry, "sensor", "tracks") == "1240"


async def test_restart_time_ignores_clock_noise(
    hass: HomeAssistant, setup_entry: Any, sound: SoundServer, freezer: FrozenDateTimeFactory
) -> None:
    """The restart time moves on a restart, not on every poll."""
    entry = await setup_entry(SCOPE_NONE)
    first = state_of(hass, entry, "sensor", "started")
    sound.patch("/health", uptime=86400.5 + 61 + 4)
    await _tick(hass, freezer)
    assert state_of(hass, entry, "sensor", "started") == first

    sound.patch("/health", uptime=12.0)
    await _tick(hass, freezer)
    assert state_of(hass, entry, "sensor", "started") != first


async def test_version_hidden_from_this_caller(
    hass: HomeAssistant, setup_entry: Any, sound: SoundServer
) -> None:
    """SOUND leaves the version out for a caller it does not trust with it."""
    health = load("health")
    del health["version"]
    sound.route("/health", "open", health)
    entry = await setup_entry(SCOPE_NONE)
    assert state_of(hass, entry, "sensor", "version") == STATE_UNKNOWN


async def test_refused_key_at_setup_starts_reauth(
    hass: HomeAssistant, setup_entry: Any, sound: SoundServer
) -> None:
    """A key SOUND no longer accepts stops the setup and asks for a new one."""
    sound.owner_key = "rotated-rotated-rotated"
    entry = await setup_entry(SCOPE_OWNER)
    assert entry.state is ConfigEntryState.SETUP_ERROR
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert [flow["context"]["source"] for flow in flows] == [SOURCE_REAUTH]


async def test_refused_key_later_starts_reauth(
    hass: HomeAssistant, setup_entry: Any, sound: SoundServer, freezer: FrozenDateTimeFactory
) -> None:
    """A key rotated while running is noticed on the next keyed read."""
    await setup_entry(SCOPE_OWNER)
    sound.owner_key = "rotated-rotated-rotated"
    await _tick(hass, freezer)
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert [flow["context"]["source"] for flow in flows] == [SOURCE_REAUTH]


async def test_refused_limited_key_at_setup_starts_reauth(
    hass: HomeAssistant, setup_entry: Any, sound: SoundServer
) -> None:
    """A limited key has one keyed read at setup, and a refusal there counts."""
    sound.limited_keys = set()
    entry = await setup_entry(SCOPE_LIMITED)
    assert entry.state is ConfigEntryState.SETUP_ERROR
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert [flow["context"]["source"] for flow in flows] == [SOURCE_REAUTH]
