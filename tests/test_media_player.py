"""Tests for the SOUND player: the queue, the speakers, and what a speaker is given.

The speakers are stand-ins that do what the speaker integrations of Home
Assistant do with a `media-source://` address (Cast, Sonos and DLNA were
read for this, 2026.12.3): ask the media source for a real address, and
report what they play. So a test sees the address a speaker would fetch.
"""

import asyncio
from datetime import timedelta
from typing import Any
from unittest.mock import patch

from freezegun.api import FrozenDateTimeFactory
from homeassistant.components import media_source
from homeassistant.components.media_player import (
    BrowseError,
    MediaPlayerEntity,
    MediaPlayerEntityFeature,
    MediaPlayerState,
)
from homeassistant.config_entries import SOURCE_REAUTH
from homeassistant.core import HomeAssistant, State
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant.common import (
    MockConfigEntry,
    async_fire_time_changed,
    mock_restore_cache,
    setup_test_component_platform,
)
from pytest_homeassistant.typing import ClientSessionGenerator, WebSocketGenerator

from custom_components.streamline_sound.const import (
    CONF_SPEAKERS,
    DOMAIN,
    SCOPE_LIMITED,
    SCOPE_NONE,
    SCOPE_OWNER,
)

from .conftest import (
    BASE_URL,
    COVER_BYTES,
    COVER_HASH,
    LIMITED_KEY,
    OWNER_KEY,
    STREAM_TOKEN,
    TRACK_2_PATH_ENCODED,
    TRACK_PATH_ENCODED,
    SoundServer,
    entity_id,
    load,
)

ALBUM_TRACKS = "/api/library/albums/Big%20Star%3A%3A%231%20Record/tracks"
ARTIFACTS_1 = f"/api/v1/tracks/{TRACK_PATH_ENCODED}/artifacts"
ARTIFACTS_2 = f"/api/v1/tracks/{TRACK_2_PATH_ENCODED}/artifacts"
# The tracks of the album fixture are 200.5 seconds long.
WHOLE_TRACK = timedelta(seconds=195)

_FULL = (
    MediaPlayerEntityFeature.PLAY_MEDIA
    | MediaPlayerEntityFeature.PLAY
    | MediaPlayerEntityFeature.PAUSE
    | MediaPlayerEntityFeature.STOP
    | MediaPlayerEntityFeature.SEEK
    | MediaPlayerEntityFeature.VOLUME_SET
    | MediaPlayerEntityFeature.VOLUME_MUTE
)


class Speaker(MediaPlayerEntity):
    """A stand-in for a speaker of another integration."""

    _attr_should_poll = False

    def __init__(self, name: str, features: MediaPlayerEntityFeature = _FULL) -> None:
        """Initialize the speaker."""
        self._attr_name = name
        self._attr_unique_id = f"speaker-{name}"
        self._attr_supported_features = features
        self._attr_state = MediaPlayerState.IDLE
        self._attr_volume_level = 0.4
        self._attr_is_volume_muted = False
        # Whether it reports playing as soon as it has an address.
        self.plays = True
        self.fails: Exception | None = None
        # What Home Assistant asked it to play, and the addresses it got.
        self.requests: list[tuple[str, str, dict[str, Any]]] = []
        self.addresses: list[str] = []
        self.commands: list[Any] = []
        # What a forced update finds, for a speaker that is only asked now and then.
        self.on_update: tuple[MediaPlayerState, dict[str, Any]] | None = None
        # Whether it plays inside the play call, and returns when the track
        # is over, as Home Assistant's Apple TV integration does. `finish`
        # ends the track; `ends_as` is what it reports then.
        self.inside_call = False
        self.ends_as: MediaPlayerState | None = MediaPlayerState.IDLE
        self.breaks: Exception | None = None
        self._over: asyncio.Event | None = None
        self._calls: list[asyncio.Event] = []
        # Whether it takes its time to open a track, until `open` is called.
        # While it does, it neither plays nor hears a stop, as pyatv does
        # not; a cancelled call is cleaned up and counted.
        self.opens_slowly = False
        self.cancelled = 0
        self._opened: asyncio.Event | None = None
        self.stop_breaks: Exception | None = None
        # Whether it takes a stop without a word and goes on as before.
        self.deaf = False
        # Whether a cancelled call goes on loading all the same, as with a
        # speaker that is driven from another thread. `start_late` is the
        # moment it then starts to play.
        self.ignores_cancel = False
        self._late: str | None = None
        # Whether it takes one command at a time, the next waiting for the
        # one before to return.
        self.serial = False
        self._one_at_a_time = asyncio.Lock()

    async def async_play_media(self, media_type: str, media_id: str, **kwargs: Any) -> None:
        """Play, one command at a time if it is that kind."""
        if not self.serial:
            await self._play(media_type, media_id, **kwargs)
            return
        async with self._one_at_a_time:
            await self._play(media_type, media_id, **kwargs)

    async def _play(self, media_type: str, media_id: str, **kwargs: Any) -> None:
        """Resolve a media source address the way a real speaker integration does."""
        self.requests.append((media_type, media_id, kwargs))
        if self.fails is not None:
            raise self.fails
        busy = (self._over is not None and not self._over.is_set()) or (
            self._opened is not None and not self._opened.is_set()
        )
        if busy:
            # One track at a time, as with the real thing.
            raise HomeAssistantError("already playing a track")
        if media_source.is_media_source_id(media_id):
            item = await media_source.async_resolve_media(self.hass, media_id, self.entity_id)
            media_id = item.url
        self.addresses.append(media_id)
        try:
            if self.opens_slowly:
                self._opened = opened = asyncio.Event()
                self._calls.append(opened)
                await opened.wait()
            if self.plays:
                self.report(MediaPlayerState.PLAYING, media_content_id=media_id)
            if self.inside_call:
                self._over = over = asyncio.Event()
                self._calls.append(over)
                await over.wait()
                if self.breaks is not None:
                    raise self.breaks
                if self.plays and self.ends_as is not None:
                    self.report(self.ends_as)
        except asyncio.CancelledError:
            self.cancelled += 1
            self._opened = self._over = None
            if self.ignores_cancel:
                # The cancel does not reach the device: what was loading
                # starts yet, and what was playing plays on.
                self._late = media_id
                raise
            # The call was cancelled: whatever was opening or playing ends.
            self.report(MediaPlayerState.IDLE)
            raise

    def start_late(self) -> None:
        """Start playing a track whose call was cancelled long ago."""
        assert self._late is not None
        self.report(MediaPlayerState.PLAYING, media_content_id=self._late)
        self._late = None

    def open(self) -> None:
        """Let a speaker that opens slowly get on with the track."""
        assert self._opened is not None
        self._opened.set()

    def finish(self) -> None:
        """End the track of a speaker that plays inside its call."""
        assert self._over is not None
        self._over.set()

    def release(self) -> None:
        """Let go of every call that is still waiting, when a test is over."""
        for over in self._calls:
            over.set()

    def report(self, state: MediaPlayerState, **attributes: Any) -> None:
        """Report a state, as a speaker does when something happens on it."""
        self._attr_state = state
        for name, value in attributes.items():
            setattr(self, f"_attr_{name}", value)
        self.async_write_ha_state()

    async def async_update(self) -> None:
        """Answer a forced update."""
        if self.on_update is not None:
            state, attributes = self.on_update
            self._attr_state = state
            for name, value in attributes.items():
                setattr(self, f"_attr_{name}", value)

    async def async_media_pause(self) -> None:
        """Pause."""
        self.commands.append("pause")
        self.report(MediaPlayerState.PAUSED)

    async def async_media_play(self) -> None:
        """Go on."""
        self.commands.append("play")
        self.report(MediaPlayerState.PLAYING)

    async def async_media_stop(self) -> None:
        """Stop, one command at a time if it is that kind."""
        if not self.serial:
            await self._stop()
            return
        async with self._one_at_a_time:
            await self._stop()

    async def _stop(self) -> None:
        """Stop."""
        self.commands.append("stop")
        if self.stop_breaks is not None:
            raise self.stop_breaks
        if self.deaf:
            return
        if self._opened is not None and not self._opened.is_set():
            # Still opening the track: the stop is not heard.
            return
        if self._over is not None:
            self._over.set()
        self.report(MediaPlayerState.IDLE)

    async def async_media_seek(self, position: float) -> None:
        """Jump."""
        self.commands.append(("seek", position))

    async def async_set_volume_level(self, volume: float) -> None:
        """Set the volume."""
        self.commands.append(("volume", volume))
        self.report(self._attr_state, volume_level=volume)

    async def async_mute_volume(self, mute: bool) -> None:
        """Mute."""
        self.commands.append(("mute", mute))
        self.report(self._attr_state, is_volume_muted=mute)


class PolledSpeaker(MediaPlayerEntity):
    """A stand-in for a speaker like Home Assistant's Roku (read at 2026.12.3).

    It has no Stop, only a pause, and the pause is the play/pause key of its
    remote: pressed unless its last report said "paused" or "off". It takes
    one command at a time. And it reports only when it is asked: `poll` is
    one of its reports, `device` is what it really does meanwhile.
    """

    _attr_should_poll = False
    _attr_supported_features = (
        MediaPlayerEntityFeature.PLAY_MEDIA
        | MediaPlayerEntityFeature.PLAY
        | MediaPlayerEntityFeature.PAUSE
    )

    def __init__(self, name: str) -> None:
        """Initialize the speaker."""
        self._attr_name = name
        self._attr_unique_id = f"polled-{name}"
        self._attr_state = MediaPlayerState.IDLE
        # idle, loading, playing or paused.
        self.device = "idle"
        self.requests: list[tuple[str, str, dict[str, Any]]] = []
        self.addresses: list[str] = []
        self.commands: list[str] = []
        # How often the play/pause key was really pressed.
        self.keys = 0
        # Whether a play call waits, as when the address is slow to come,
        # until `let_go`.
        self.slow = False
        # Whether the track before plays on for a moment after the launch.
        self.lingers = False
        self._hold: asyncio.Event | None = None
        self._calls: list[asyncio.Event] = []
        self._one_at_a_time = asyncio.Lock()
        self._polls = 0

    async def async_play_media(self, media_type: str, media_id: str, **kwargs: Any) -> None:
        """Launch the track. It loads for a while before it plays."""
        async with self._one_at_a_time:
            self.requests.append((media_type, media_id, kwargs))
            item = await media_source.async_resolve_media(self.hass, media_id, self.entity_id)
            self.addresses.append(item.url)
            if self.slow:
                self._hold = hold = asyncio.Event()
                self._calls.append(hold)
                await hold.wait()
            if not (self.lingers and self.device == "playing"):
                self.device = "loading"

    def let_go(self) -> None:
        """Let a slow play call return."""
        assert self._hold is not None
        self._hold.set()

    def release(self) -> None:
        """Let go of every call that is still waiting, when a test is over."""
        for hold in self._calls:
            hold.set()

    async def async_media_pause(self) -> None:
        """Press the play/pause key, unless the last report said it is paused."""
        async with self._one_at_a_time:
            self.commands.append("pause")
            if self._attr_state not in (MediaPlayerState.OFF, MediaPlayerState.PAUSED):
                self._key()

    async def async_media_play(self) -> None:
        """Press the play/pause key, unless the last report said it is playing."""
        async with self._one_at_a_time:
            self.commands.append("play")
            if self._attr_state not in (MediaPlayerState.OFF, MediaPlayerState.PLAYING):
                self._key()

    def _key(self) -> None:
        """The key toggles what plays. While a track loads it does nothing."""
        self.keys += 1
        if self.device == "playing":
            self.device = "paused"
        elif self.device == "paused":
            self.device = "playing"

    def poll(self) -> None:
        """Report what the device does now. Each report of a track is a new one."""
        self._look()
        self.async_write_ha_state()

    async def async_update(self) -> None:
        """Answer when asked out of turn. Home Assistant writes the report."""
        self._look()

    def _look(self) -> None:
        self._polls += 1
        self._attr_state = {
            "idle": MediaPlayerState.IDLE,
            "loading": MediaPlayerState.ON,
            "playing": MediaPlayerState.PLAYING,
            "paused": MediaPlayerState.PAUSED,
        }[self.device]
        self._attr_media_position = self._polls

    def stale_report(self) -> None:
        """Report again what the last report said, whatever the device does now."""
        self._polls += 1
        self._attr_media_position = self._polls
        self.async_write_ha_state()


class House:
    """A Home Assistant with speakers and one SOUND server."""

    def __init__(self, hass: HomeAssistant, entry: MockConfigEntry, speakers: list[Any]) -> None:
        """Remember what was set up."""
        self.hass = hass
        self.entry = entry
        self.speakers = {speaker.entity_id: speaker for speaker in speakers}
        # Whether to wait after an action until Home Assistant has nothing
        # left to do. It never has while a speaker is inside its play call.
        self.patient = True
        found = entity_id(hass, entry, "media_player", "player")
        assert found is not None
        self.player = found

    @property
    def state(self) -> State:
        """Return the player's state."""
        state = self.hass.states.get(self.player)
        assert state is not None
        return state

    def uri(self, *parts: str) -> str:
        """Return the address of a place in the library."""
        return "/".join([f"media-source://{DOMAIN}", self.entry.entry_id, *parts])

    @property
    def album(self) -> str:
        """Return the address of the album of the fixtures."""
        return self.uri("album", "Big%20Star", "%231%20Record")

    @property
    def track_1(self) -> str:
        """Return the address of the album's first track."""
        return self.uri("track", TRACK_PATH_ENCODED)

    @property
    def track_2(self) -> str:
        """Return the address of the album's second track."""
        return self.uri("track", TRACK_2_PATH_ENCODED)

    async def call(self, service: str, **data: Any) -> None:
        """Call an action on the player."""
        await self.hass.services.async_call(
            "media_player", service, {"entity_id": self.player, **data}, blocking=True
        )
        await (self.hass.async_block_till_done() if self.patient else _settle())

    async def play(self, address: str, **data: Any) -> None:
        """Play a place of the library."""
        await self.call("play_media", media_content_id=address, media_content_type="music", **data)


@pytest.fixture
async def make_house(hass: HomeAssistant, setup_entry: Any, sound: SoundServer) -> Any:
    """Return a function that sets up speakers and then the SOUND server."""

    made: list[Any] = []

    async def _make(
        scope: str = SCOPE_LIMITED, speakers: list[Any] | None = None, **entry: Any
    ) -> House:
        if speakers is None:
            speakers = [Speaker("Kitchen"), Speaker("Office")]
        made.extend(speakers)
        assert await async_setup_component(hass, "media_source", {})
        setup_test_component_platform(hass, "media_player", speakers)
        assert await async_setup_component(
            hass, "media_player", {"media_player": {"platform": "test"}}
        )
        await hass.async_block_till_done()
        return House(hass, await setup_entry(scope, **entry), speakers)

    yield _make
    # What a failed test left waiting must not keep Home Assistant from
    # stopping: a speaker inside its play call, or the player waiting for one.
    for speaker in made:
        speaker.release()
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=10))
    await _settle()


async def _settle() -> None:
    """Let everything that is ready run, without waiting for what is not.

    `async_block_till_done` waits for a speaker that is still inside its
    play call, which is the whole length of a track.
    """
    for _ in range(200):
        await asyncio.sleep(0)


async def _pass(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, time: timedelta, patient: bool = True
) -> None:
    """Let time pass, and the timers that are due run."""
    freezer.tick(time)
    async_fire_time_changed(hass)
    await (hass.async_block_till_done() if patient else _settle())


async def _finish(hass: HomeAssistant, freezer: FrozenDateTimeFactory, speaker: Speaker) -> None:
    """Let a speaker play a track to its end."""
    await _pass(hass, freezer, WHOLE_TRACK)
    speaker.report(MediaPlayerState.IDLE)
    await hass.async_block_till_done()


def _shorten(sound: SoundServer, seconds: float) -> None:
    """Make the tracks of the album fixture this short."""
    tracks = [{**track, "duration": seconds} for track in load("album_tracks")["tracks"]]
    sound.patch(ALBUM_TRACKS, tracks=tracks)


def _library_calls(sound: SoundServer) -> list[str]:
    """Return the routes asked that are not the once-a-minute status reads."""
    status = {"/health", "/api/library/generation", "/api/library/stats", "/scan/status"}
    return [url.raw_path for url, _ in sound.calls() if url.raw_path not in status]


# The speakers.


async def test_the_speakers_are_the_sources(hass: HomeAssistant, make_house: Any) -> None:
    """Every media player that can be told to play is offered, and nothing else."""
    mute = Speaker("Doorbell", MediaPlayerEntityFeature.VOLUME_SET)
    house = await make_house(speakers=[Speaker("Office"), Speaker("Kitchen"), mute])
    assert house.state.state == MediaPlayerState.IDLE
    # By name, without the one that cannot play media and without the player itself.
    assert house.state.attributes["source_list"] == ["Kitchen", "Office"]
    assert house.state.attributes.get("source") is None
    assert house.state.attributes["speaker"] is None


async def test_speakers_with_one_name_are_told_apart(hass: HomeAssistant, make_house: Any) -> None:
    """Two speakers of one name are listed with their entity ids."""
    first, second = Speaker("Kitchen"), Speaker("Kitchen")
    second._attr_unique_id = "speaker-kitchen-2"
    house = await make_house(speakers=[first, second])
    assert house.state.attributes["source_list"] == [
        "Kitchen (media_player.kitchen)",
        "Kitchen (media_player.kitchen_2)",
    ]
    await house.call("select_source", source="Kitchen (media_player.kitchen_2)")
    assert house.state.attributes["speaker"] == "media_player.kitchen_2"


async def test_the_option_narrows_the_speakers(hass: HomeAssistant, make_house: Any) -> None:
    """With speakers chosen in the options, only those are offered."""
    house = await make_house(options={CONF_SPEAKERS: ["media_player.office"]})
    assert house.state.attributes["source_list"] == ["Office"]
    # A change of the option shows without a reload.
    hass.config_entries.async_update_entry(house.entry, options={CONF_SPEAKERS: []})
    await hass.async_block_till_done()
    assert house.state.attributes["source_list"] == ["Kitchen", "Office"]


async def test_a_speaker_added_later_is_offered(hass: HomeAssistant, make_house: Any) -> None:
    """The list follows the media players of the house."""
    house = await make_house()
    hass.states.async_set(
        "media_player.garage",
        "idle",
        {"friendly_name": "Garage", "supported_features": int(_FULL)},
    )
    await hass.async_block_till_done()
    assert house.state.attributes["source_list"] == ["Garage", "Kitchen", "Office"]
    hass.states.async_remove("media_player.garage")
    await hass.async_block_till_done()
    assert house.state.attributes["source_list"] == ["Kitchen", "Office"]


async def test_choosing_a_speaker(hass: HomeAssistant, make_house: Any) -> None:
    """A speaker is chosen by its name or its entity id, and its volume shows."""
    house = await make_house()
    await house.call("select_source", source="Office")
    assert house.state.attributes["source"] == "Office"
    assert house.state.attributes["speaker"] == "media_player.office"
    assert house.state.attributes["volume_level"] == 0.4
    await house.call("select_source", source="media_player.kitchen")
    assert house.state.attributes["source"] == "Kitchen"
    with pytest.raises(ServiceValidationError) as raised:
        await house.call("select_source", source="Attic")
    assert raised.value.translation_key == "unknown_speaker"
    assert house.state.attributes["source"] == "Kitchen"


async def test_no_speaker_chosen(hass: HomeAssistant, make_house: Any, sound: SoundServer) -> None:
    """With several speakers and none chosen, playing says to pick one."""
    house = await make_house()
    with pytest.raises(ServiceValidationError) as raised:
        await house.play(house.album)
    assert raised.value.translation_key == "no_speaker"
    assert all(not speaker.requests for speaker in house.speakers.values())
    assert house.state.attributes["queue_size"] == 0


async def test_the_only_speaker_is_chosen_by_itself(hass: HomeAssistant, make_house: Any) -> None:
    """A house with one speaker needs no choosing."""
    only = Speaker("Kitchen")
    house = await make_house(speakers=[only])
    await house.play(house.track_1)
    assert house.state.attributes["source"] == "Kitchen"
    assert len(only.addresses) == 1


async def test_the_speaker_is_remembered(hass: HomeAssistant, make_house: Any) -> None:
    """The chosen speaker survives a restart. The queue does not."""
    mock_restore_cache(
        hass,
        [State("media_player.sound_sound_test", "playing", {"speaker": "media_player.office"})],
    )
    house = await make_house()
    assert house.player == "media_player.sound_sound_test"
    assert house.state.attributes["source"] == "Office"
    assert house.state.state == MediaPlayerState.IDLE
    assert house.state.attributes["queue_size"] == 0


# What a speaker is given.


@pytest.mark.parametrize(("scope", "key"), [(SCOPE_OWNER, OWNER_KEY), (SCOPE_LIMITED, LIMITED_KEY)])
async def test_a_speaker_gets_a_token_address_and_never_the_key(
    hass: HomeAssistant, make_house: Any, sound: SoundServer, scope: str, key: str
) -> None:
    """The speaker is handed the media source address, and resolves it to a token address."""
    house = await make_house(scope)
    kitchen = house.speakers["media_player.kitchen"]
    await house.call("select_source", source="Kitchen")
    await house.play(house.track_1)

    # What the speaker was told: the address the media browser would give,
    # as music, and nothing else (Home Assistant itself adds the empty `extra`).
    assert kitchen.requests == [("music", house.track_1, {"extra": {}})]
    # What the speaker would fetch.
    assert len(kitchen.addresses) == 1
    address = kitchen.addresses[0]
    assert address.startswith(f"{BASE_URL}/api/v1/tracks/")
    assert f"token={STREAM_TOKEN}" in address
    assert "key=" not in address
    assert key not in address
    # Nothing Home Assistant shows of the player carries the key or a token.
    shown = repr(house.state.as_dict())
    assert key not in shown
    assert STREAM_TOKEN not in shown
    assert house.state.attributes["media_content_id"] == house.track_1
    assert house.state.state == MediaPlayerState.PLAYING


async def test_playing_a_track_asks_sound_once(
    hass: HomeAssistant, make_house: Any, sound: SoundServer
) -> None:
    """One track costs SOUND one request: the speaker's own, for its address."""
    house = await make_house()
    await house.call("select_source", source="Kitchen")
    await house.play(house.track_1)
    assert _library_calls(sound) == [ARTIFACTS_1]


# The queue.


async def test_an_album_is_queued_in_album_order(
    hass: HomeAssistant, make_house: Any, sound: SoundServer
) -> None:
    """Playing an album asks SOUND for its tracks once, and starts the first."""
    house = await make_house()
    await house.call("select_source", source="Kitchen")
    await house.play(house.album)
    attributes = house.state.attributes
    assert house.state.state == MediaPlayerState.PLAYING
    assert (attributes["queue_position"], attributes["queue_size"]) == (1, 2)
    assert attributes["media_title"] == "Feel"
    assert attributes["media_artist"] == "Big Star"
    assert attributes["media_album_name"] == "#1 Record"
    assert attributes["media_track"] == 1
    assert attributes["media_duration"] == 200
    assert attributes["media_content_id"] == house.track_1
    # The album's tracks, then the first track's address. The second is not
    # asked for until it is its turn.
    assert _library_calls(sound) == [ALBUM_TRACKS, ARTIFACTS_1]


async def test_the_next_track_follows_a_track_played_to_its_end(
    hass: HomeAssistant, make_house: Any, sound: SoundServer, freezer: FrozenDateTimeFactory
) -> None:
    """When the speaker has played a track through, the next one is sent."""
    house = await make_house()
    kitchen = house.speakers["media_player.kitchen"]
    await house.call("select_source", source="Kitchen")
    await house.play(house.album)
    await _finish(hass, freezer, kitchen)
    assert [request[1] for request in kitchen.requests] == [house.track_1, house.track_2]
    assert house.state.attributes["media_title"] == "The Ballad of El Goodo"
    assert house.state.attributes["queue_position"] == 2
    assert house.state.state == MediaPlayerState.PLAYING
    assert sound.count(ARTIFACTS_2) == 1

    # After the last track the queue is through, and Play starts it again.
    await _finish(hass, freezer, kitchen)
    assert len(kitchen.requests) == 2
    assert house.state.state == MediaPlayerState.IDLE
    assert house.state.attributes["queue_position"] == 1
    await house.call("media_play")
    assert kitchen.requests[-1][1] == house.track_1


async def test_a_track_stopped_on_the_speaker_starts_nothing(
    hass: HomeAssistant, make_house: Any, freezer: FrozenDateTimeFactory
) -> None:
    """A speaker stopped by hand part way through is left alone."""
    house = await make_house()
    kitchen = house.speakers["media_player.kitchen"]
    await house.call("select_source", source="Kitchen")
    await house.play(house.album)
    await _pass(hass, freezer, timedelta(seconds=60))
    kitchen.report(MediaPlayerState.IDLE)
    await hass.async_block_till_done()
    assert len(kitchen.requests) == 1
    assert house.state.state == MediaPlayerState.IDLE
    # The place in the queue is kept, so Play starts that track again.
    assert house.state.attributes["queue_position"] == 1


async def test_a_speaker_that_never_plays_is_not_fed_the_queue(
    hass: HomeAssistant, make_house: Any, sound: SoundServer, freezer: FrozenDateTimeFactory
) -> None:
    """A speaker that cannot play the stream gets one track, not the whole queue."""
    house = await make_house()
    kitchen = house.speakers["media_player.kitchen"]
    kitchen.plays = False
    await house.call("select_source", source="Kitchen")
    await house.play(house.album)
    assert house.state.state == MediaPlayerState.BUFFERING
    # It says nothing at all. After a while the track is given up.
    await _pass(hass, freezer, timedelta(seconds=31))
    assert house.state.state == MediaPlayerState.IDLE
    # However long it sits there, or reports idle again, nothing more is sent.
    for round_ in range(20):
        await _pass(hass, freezer, timedelta(seconds=30))
        # A changed volume makes each of these a report Home Assistant passes on.
        kitchen.report(MediaPlayerState.IDLE, volume_level=round(0.1 + round_ / 100, 2))
        await hass.async_block_till_done()
    assert len(kitchen.requests) == 1
    assert _library_calls(sound) == [ALBUM_TRACKS, ARTIFACTS_1]
    assert house.state.state == MediaPlayerState.IDLE


async def test_idle_on_the_way_to_a_track_is_not_a_stop(
    hass: HomeAssistant, make_house: Any, freezer: FrozenDateTimeFactory
) -> None:
    """Speakers pass through idle before they play. That ends nothing."""
    house = await make_house()
    kitchen = house.speakers["media_player.kitchen"]
    kitchen.plays = False
    await house.call("select_source", source="Kitchen")
    await house.play(house.album)
    kitchen.report(MediaPlayerState.BUFFERING)
    await _pass(hass, freezer, timedelta(seconds=2))
    kitchen.report(MediaPlayerState.IDLE)
    await hass.async_block_till_done()
    assert house.state.state == MediaPlayerState.BUFFERING
    kitchen.report(MediaPlayerState.PLAYING, media_content_id=kitchen.addresses[0])
    await hass.async_block_till_done()
    assert house.state.state == MediaPlayerState.PLAYING
    # It then plays through, and the queue goes on.
    await _finish(hass, freezer, kitchen)
    assert [request[1] for request in kitchen.requests] == [house.track_1, house.track_2]


async def test_a_track_of_unknown_length(
    hass: HomeAssistant, make_house: Any, freezer: FrozenDateTimeFactory
) -> None:
    """A track SOUND gave no length for ends by the speaker's length, or after a while.

    A track played by its address alone, as an automation does, was never
    seen in a listing: it is named after its file and has no length.
    """
    house = await make_house()
    kitchen = house.speakers["media_player.kitchen"]
    await house.call("select_source", source="Kitchen")
    await house.play(house.track_1)
    await house.play(house.track_2, enqueue="add")
    await house.play(house.track_1, enqueue="add")
    assert house.state.attributes["media_title"] == "01 Feel"
    assert "media_duration" not in house.state.attributes

    # Ten seconds and then idle: stopped, not ended.
    await _pass(hass, freezer, timedelta(seconds=10))
    kitchen.report(MediaPlayerState.IDLE)
    await hass.async_block_till_done()
    assert len(kitchen.requests) == 1
    assert house.state.state == MediaPlayerState.IDLE

    # Forty seconds with no length known anywhere: taken as its end.
    await house.call("media_play")
    await _pass(hass, freezer, timedelta(seconds=40))
    kitchen.report(MediaPlayerState.IDLE)
    await hass.async_block_till_done()
    assert [request[1] for request in kitchen.requests] == [
        house.track_1,
        house.track_1,
        house.track_2,
    ]

    # The speaker says this one is 100 seconds long. Forty are not its end.
    kitchen.report(MediaPlayerState.PLAYING, media_duration=100)
    await hass.async_block_till_done()
    assert house.state.attributes["media_duration"] == 100
    await _pass(hass, freezer, timedelta(seconds=40))
    kitchen.report(MediaPlayerState.IDLE)
    await hass.async_block_till_done()
    assert len(kitchen.requests) == 3
    assert house.state.state == MediaPlayerState.IDLE


async def test_a_speaker_asked_only_now_and_then(
    hass: HomeAssistant, make_house: Any, freezer: FrozenDateTimeFactory
) -> None:
    """Before giving a track up, the speaker is asked for its state once."""
    house = await make_house()
    kitchen = house.speakers["media_player.kitchen"]
    kitchen.plays = False
    await house.call("select_source", source="Kitchen")
    await house.play(house.album)
    # It is playing, but has not told Home Assistant yet.
    kitchen.on_update = (MediaPlayerState.PLAYING, {})
    await _pass(hass, freezer, timedelta(seconds=31))
    assert house.state.state == MediaPlayerState.PLAYING
    assert len(kitchen.requests) == 1


# Speakers that play inside the play call.


async def _inside_call_house(make_house: Any) -> tuple[House, Speaker]:
    """Return a house whose kitchen speaker plays inside its play call."""
    house = await make_house()
    house.patient = False
    kitchen = house.speakers["media_player.kitchen"]
    kitchen.inside_call = True
    await house.call("select_source", source="Kitchen")
    return house, kitchen


async def _done_soon(task: asyncio.Task[Any]) -> bool:
    """Whether a task ends without anything else having to happen first.

    Counted in turns of the event loop, not in seconds: the clock stands
    still in these tests, so a time limit would never run out.
    """
    for _ in range(3000):
        if task.done():
            return True
        await asyncio.sleep(0)
    return False


async def _soon(hass: HomeAssistant, action: Any) -> None:
    """Do something that must not wait for the speaker's call to return."""
    doing = hass.async_create_task(action)
    if not await _done_soon(doing):
        doing.cancel()
        pytest.fail("the action waits for the speaker's play call to return")
    await doing


async def test_a_speaker_that_plays_inside_its_call(
    hass: HomeAssistant, make_house: Any, sound: SoundServer, freezer: FrozenDateTimeFactory
) -> None:
    """A speaker whose play call lasts as long as the track still gets the next one.

    Home Assistant's Apple TV integration streams the file itself and
    returns from `play_media` when the track is over, and it reports
    "paused" then, not "idle". The end of the call is the end of the track.
    """
    house, kitchen = await _inside_call_house(make_house)
    kitchen.ends_as = MediaPlayerState.PAUSED
    await _soon(hass, house.play(house.album))
    assert house.state.state == MediaPlayerState.PLAYING
    assert house.state.attributes["queue_position"] == 1

    # Long after an ordinary speaker would have been given up, it is still playing.
    await _pass(hass, freezer, WHOLE_TRACK, patient=False)
    assert house.state.state == MediaPlayerState.PLAYING
    assert len(kitchen.requests) == 1
    # Whatever it reports meanwhile, the call has not returned: nothing has ended.
    kitchen.report(MediaPlayerState.IDLE)
    await _settle()
    kitchen.report(MediaPlayerState.PLAYING)
    await _settle()
    assert house.state.state == MediaPlayerState.PLAYING

    kitchen.finish()
    await _settle()
    assert [request[1] for request in kitchen.requests] == [house.track_1, house.track_2]
    assert house.state.attributes["queue_position"] == 2
    assert house.state.state == MediaPlayerState.PLAYING

    # After the last track the queue is through.
    await _pass(hass, freezer, WHOLE_TRACK, patient=False)
    kitchen.finish()
    await _settle()
    assert len(kitchen.requests) == 2
    assert house.state.state == MediaPlayerState.IDLE
    assert _library_calls(sound) == [ALBUM_TRACKS, ARTIFACTS_1, ARTIFACTS_2]


async def test_a_silent_speaker_that_plays_inside_its_call(
    hass: HomeAssistant, make_house: Any, freezer: FrozenDateTimeFactory
) -> None:
    """A speaker that reports nothing while its call lasts was busy for that long."""
    house, kitchen = await _inside_call_house(make_house)
    kitchen.plays = False
    playing = hass.async_create_task(house.play(house.album))
    await _settle()
    assert not playing.done()
    # It neither returns nor reports. After a while it is taken to be playing.
    await _pass(hass, freezer, timedelta(seconds=11), patient=False)
    assert await _done_soon(playing), "the play action still waits for the speaker's call"
    await playing
    assert house.state.state == MediaPlayerState.BUFFERING
    # The check that gives an ordinary speaker up leaves this one alone.
    await _pass(hass, freezer, timedelta(seconds=31), patient=False)
    assert house.state.state == MediaPlayerState.BUFFERING
    assert len(kitchen.requests) == 1

    await _pass(hass, freezer, WHOLE_TRACK, patient=False)
    kitchen.finish()
    await _settle()
    # A long call, and not a word: it might yet be an ordinary speaker that
    # was slow to take the track. When it stays silent, the call was the track.
    assert len(kitchen.requests) == 1
    await _pass(hass, freezer, timedelta(seconds=31), patient=False)
    assert [request[1] for request in kitchen.requests] == [house.track_1, house.track_2]
    assert house.state.attributes["queue_position"] == 2

    # Now it is known to play inside its call: the end of the next call is
    # the end of the track at once.
    await house.call("repeat_set", repeat="all")
    await _pass(hass, freezer, timedelta(seconds=11), patient=False)
    await _pass(hass, freezer, WHOLE_TRACK, patient=False)
    kitchen.finish()
    await _settle()
    assert [request[1] for request in kitchen.requests] == [
        house.track_1,
        house.track_2,
        house.track_1,
    ]


async def test_a_call_that_ends_early_starts_nothing(
    hass: HomeAssistant, make_house: Any, freezer: FrozenDateTimeFactory
) -> None:
    """When such a call ends part way through, or breaks, the queue stops."""
    house, kitchen = await _inside_call_house(make_house)
    await _soon(hass, house.play(house.album))
    # Stopped on the device after a minute: the call returns, with no error.
    await _pass(hass, freezer, timedelta(seconds=60), patient=False)
    kitchen.finish()
    await _settle()
    assert len(kitchen.requests) == 1
    assert house.state.state == MediaPlayerState.IDLE

    # The device drops away at the very end of a track: an error, not an end.
    await _soon(hass, house.play(house.album))
    await _pass(hass, freezer, WHOLE_TRACK, patient=False)
    kitchen.breaks = HomeAssistantError("the device went away")
    kitchen.finish()
    await _settle()
    assert len(kitchen.requests) == 2
    assert house.state.state == MediaPlayerState.IDLE


async def test_next_and_stop_on_a_speaker_inside_its_call(
    hass: HomeAssistant, make_house: Any, freezer: FrozenDateTimeFactory
) -> None:
    """Such a speaker takes one track at a time: it is stopped before the next is sent."""
    house, kitchen = await _inside_call_house(make_house)
    await _soon(hass, house.play(house.album))
    # At the very end of the track, where the stop could be taken for its end.
    await _pass(hass, freezer, WHOLE_TRACK, patient=False)

    await _soon(hass, house.call("media_next_track"))
    # Stopped first, then given the next track, and the stop started nothing by itself.
    assert kitchen.commands == ["stop"]
    assert [request[1] for request in kitchen.requests] == [house.track_1, house.track_2]
    assert house.state.attributes["queue_position"] == 2
    assert house.state.state == MediaPlayerState.PLAYING

    # Stop, at the very end of the track: the call's return must not go on to anything.
    await _pass(hass, freezer, WHOLE_TRACK, patient=False)
    await house.call("media_stop")
    assert kitchen.commands == ["stop", "stop"]
    assert len(kitchen.requests) == 2
    assert house.state.state == MediaPlayerState.IDLE


async def test_two_nexts_at_once_on_a_speaker_inside_its_call(
    hass: HomeAssistant, make_house: Any
) -> None:
    """Commands that overlap are taken one at a time, and the last one wins.

    The speaker refuses a second track while it has one, so a command that
    slips past the one before it would lose the speaker: idle on the card,
    and the music playing on.
    """
    house, kitchen = await _inside_call_house(make_house)
    await _soon(hass, house.play(house.album))
    await house.play(house.track_1, enqueue="add")
    assert house.state.attributes["queue_size"] == 3

    first = hass.async_create_task(house.call("media_next_track"))
    second = hass.async_create_task(house.call("media_next_track"))
    assert await _done_soon(first)
    assert await _done_soon(second)
    await first
    await second
    # Stopped once, and sent only the track the second Next asked for.
    assert kitchen.commands == ["stop"]
    assert [request[1] for request in kitchen.requests] == [house.track_1, house.track_1]
    assert house.state.attributes["queue_position"] == 3
    assert house.state.state == MediaPlayerState.PLAYING
    assert kitchen.state == MediaPlayerState.PLAYING


async def test_stop_while_a_track_is_still_opening(
    hass: HomeAssistant, make_house: Any, freezer: FrozenDateTimeFactory
) -> None:
    """A speaker that is opening a track does not hear a stop. Its call is cancelled."""
    house, kitchen = await _inside_call_house(make_house)
    kitchen.opens_slowly = True
    playing = hass.async_create_task(house.play(house.album))
    await _settle()
    assert not playing.done()

    stopping = hass.async_create_task(house.call("media_stop"))
    await _settle()
    assert house.state.state == MediaPlayerState.IDLE
    assert kitchen.commands == ["stop"]
    assert kitchen.cancelled == 0
    # It had its chance to stop. Then the call is cancelled, which it cannot ignore.
    await _pass(hass, freezer, timedelta(seconds=6), patient=False)
    assert await _done_soon(stopping)
    assert await _done_soon(playing)
    await stopping
    await playing
    assert kitchen.cancelled == 1
    assert kitchen.state == MediaPlayerState.IDLE
    assert house.state.state == MediaPlayerState.IDLE
    # Nothing starts afterwards, and the player has its hold back: Play works.
    await _pass(hass, freezer, timedelta(minutes=5), patient=False)
    assert len(kitchen.requests) == 1
    kitchen.opens_slowly = False
    await _soon(hass, house.call("media_play"))
    assert len(kitchen.requests) == 2
    assert house.state.state == MediaPlayerState.PLAYING


async def test_next_while_a_track_is_still_opening(
    hass: HomeAssistant, make_house: Any, freezer: FrozenDateTimeFactory
) -> None:
    """The track that is opening is cancelled before the next one is sent."""
    house, kitchen = await _inside_call_house(make_house)
    kitchen.opens_slowly = True
    playing = hass.async_create_task(house.play(house.album))
    await _settle()
    skipping = hass.async_create_task(house.call("media_next_track"))
    await _settle()
    # Not sent yet: the speaker still has the first one.
    assert len(kitchen.requests) == 1
    await _pass(hass, freezer, timedelta(seconds=6), patient=False)
    kitchen.open()
    assert await _done_soon(skipping)
    assert await _done_soon(playing)
    await skipping
    await playing
    assert kitchen.cancelled == 1
    assert [request[1] for request in kitchen.requests] == [house.track_1, house.track_2]
    assert house.state.attributes["queue_position"] == 2
    assert house.state.state == MediaPlayerState.PLAYING


async def test_another_speaker_while_a_track_is_still_opening(
    hass: HomeAssistant, make_house: Any, freezer: FrozenDateTimeFactory
) -> None:
    """Choosing another speaker takes the track off the one that was opening it."""
    house, kitchen = await _inside_call_house(make_house)
    office = house.speakers["media_player.office"]
    kitchen.opens_slowly = True
    playing = hass.async_create_task(house.play(house.album))
    await _settle()
    moving = hass.async_create_task(house.call("select_source", source="Office"))
    await _pass(hass, freezer, timedelta(seconds=6), patient=False)
    assert await _done_soon(moving)
    assert await _done_soon(playing)
    await moving
    await playing
    # Not in both rooms: the kitchen's call was cancelled, the office plays.
    assert kitchen.cancelled == 1
    assert kitchen.state == MediaPlayerState.IDLE
    assert [request[1] for request in office.requests] == [house.track_1]
    assert house.state.attributes["source"] == "Office"
    assert house.state.state == MediaPlayerState.PLAYING


async def test_stop_while_a_next_is_waiting_for_the_speaker(
    hass: HomeAssistant, make_house: Any, freezer: FrozenDateTimeFactory
) -> None:
    """A Stop that comes while an earlier command still waits is the one that counts."""
    house, kitchen = await _inside_call_house(make_house)
    kitchen.opens_slowly = True
    playing = hass.async_create_task(house.play(house.album))
    await _settle()
    skipping = hass.async_create_task(house.call("media_next_track"))
    await _settle()
    stopping = hass.async_create_task(house.call("media_stop"))
    await _pass(hass, freezer, timedelta(seconds=6), patient=False)
    await _pass(hass, freezer, timedelta(seconds=6), patient=False)
    for task in (playing, skipping, stopping):
        assert await _done_soon(task)
        await task
    # The track that was opening is gone, and the next one was never sent.
    assert kitchen.cancelled == 1
    assert len(kitchen.requests) == 1
    assert kitchen.state == MediaPlayerState.IDLE
    assert house.state.state == MediaPlayerState.IDLE
    await _pass(hass, freezer, timedelta(minutes=5), patient=False)
    assert len(kitchen.requests) == 1


async def test_stop_while_the_music_is_moving_to_another_speaker(
    hass: HomeAssistant, make_house: Any, freezer: FrozenDateTimeFactory
) -> None:
    """Stop during a change of speaker: the new speaker is not started after all."""
    house, kitchen = await _inside_call_house(make_house)
    office = house.speakers["media_player.office"]
    kitchen.opens_slowly = True
    playing = hass.async_create_task(house.play(house.album))
    await _settle()
    moving = hass.async_create_task(house.call("select_source", source="Office"))
    await _settle()
    stopping = hass.async_create_task(house.call("media_stop"))
    await _pass(hass, freezer, timedelta(seconds=6), patient=False)
    await _pass(hass, freezer, timedelta(seconds=6), patient=False)
    for task in (playing, moving, stopping):
        assert await _done_soon(task)
        await task
    assert kitchen.cancelled == 1
    assert not office.requests
    assert house.state.state == MediaPlayerState.IDLE
    assert house.state.attributes["source"] == "Office"


async def test_stop_after_the_player_let_go_of_a_speaker_inside_its_call(
    hass: HomeAssistant, make_house: Any, freezer: FrozenDateTimeFactory
) -> None:
    """A play call that is still running is stopped by Stop, session or no session.

    The speaker names another programme, so the player lets go of it. The
    call it made is still running all the same, and Stop must still reach it.
    """
    house, kitchen = await _inside_call_house(make_house)
    await _soon(hass, house.play(house.album))
    await _pass(hass, freezer, timedelta(seconds=30), patient=False)
    kitchen.report(MediaPlayerState.PLAYING, media_content_id="https://radio.example/stream")
    await _settle()
    assert house.state.state == MediaPlayerState.IDLE
    await house.call("media_stop")
    assert kitchen.commands == ["stop"]
    assert kitchen.state == MediaPlayerState.IDLE


async def test_stop_while_an_ordinary_speaker_is_still_taking_a_track(
    hass: HomeAssistant, make_house: Any
) -> None:
    """An ordinary speaker that starts the track after the stop is stopped again."""
    house = await make_house()
    house.patient = False
    kitchen = house.speakers["media_player.kitchen"]
    kitchen.opens_slowly = True
    await house.call("select_source", source="Kitchen")
    playing = hass.async_create_task(house.play(house.album))
    await _settle()
    stopping = hass.async_create_task(house.call("media_stop"))
    await _settle()
    assert kitchen.commands == ["stop"]
    # It takes the track now, and starts playing it, after the stop.
    kitchen.open()
    assert await _done_soon(stopping)
    assert await _done_soon(playing)
    await stopping
    await playing
    assert kitchen.commands == ["stop", "stop"]
    assert kitchen.state == MediaPlayerState.IDLE
    assert house.state.state == MediaPlayerState.IDLE
    assert kitchen.cancelled == 0


async def test_pause_on_a_speaker_inside_its_call_is_a_stop(
    hass: HomeAssistant, make_house: Any, freezer: FrozenDateTimeFactory
) -> None:
    """Such a speaker cannot pause: a pause there ends the call, and with it the track.

    Pause stays on offer all the same, because Home Assistant refuses a
    pause the player does not offer, and "pause the music" must not leave
    the speaker playing. It stops the track and keeps the place, even in a
    track's last seconds, and the player says so for the card to show Stop.
    """
    house, kitchen = await _inside_call_house(make_house)
    assert house.state.attributes["pause_stops"] is False
    await _soon(hass, house.play(house.album))
    features = MediaPlayerEntityFeature(house.state.attributes["supported_features"])
    assert features & MediaPlayerEntityFeature.PAUSE
    assert house.state.attributes["pause_stops"] is True

    # Through the action, as an automation or a voice assistant does it.
    await _pass(hass, freezer, WHOLE_TRACK, patient=False)
    await house.call("media_pause")
    assert kitchen.commands == ["stop"]
    assert len(kitchen.requests) == 1
    assert kitchen.state == MediaPlayerState.IDLE
    assert house.state.state == MediaPlayerState.IDLE
    assert house.state.attributes["queue_position"] == 1

    # Play starts the track again from its beginning. The speaker is known
    # for what it is now, also while nothing plays.
    await _soon(hass, house.call("media_play"))
    assert kitchen.requests[-1][1] == house.track_1
    # The play/pause action stops it too.
    await house.call("media_play_pause")
    assert kitchen.commands == ["stop", "stop"]
    assert house.state.state == MediaPlayerState.IDLE
    assert house.state.attributes["pause_stops"] is True


async def test_pause_on_an_ordinary_speaker_pauses(hass: HomeAssistant, make_house: Any) -> None:
    """Where a pause holds the track, it is passed on, and the player says it pauses."""
    house = await make_house()
    kitchen = house.speakers["media_player.kitchen"]
    await house.call("select_source", source="Kitchen")
    # With nothing playing a pause is nothing.
    await house.call("media_pause")
    assert kitchen.commands == []
    await house.play(house.album)
    assert house.state.attributes["pause_stops"] is False
    await house.call("media_pause")
    assert kitchen.commands == ["pause"]
    assert house.state.state == MediaPlayerState.PAUSED


async def test_pause_while_a_track_is_on_its_way_calls_it_off(
    hass: HomeAssistant, make_house: Any, freezer: FrozenDateTimeFactory
) -> None:
    """There is nothing to pause yet, and the track would start regardless: it is stopped.

    Meanwhile the player shows "buffering", whatever the speaker shows of
    the track before, so the card offers Stop and not Play.
    """
    house = await make_house()
    house.patient = False
    kitchen = house.speakers["media_player.kitchen"]
    await house.call("select_source", source="Kitchen")
    await house.play(house.album)
    await house.call("media_pause")
    assert house.state.state == MediaPlayerState.PAUSED

    kitchen.opens_slowly = True
    skipping = hass.async_create_task(house.call("media_next_track"))
    await _settle()
    assert kitchen.state == MediaPlayerState.PAUSED
    assert house.state.state == MediaPlayerState.BUFFERING
    assert house.state.attributes["pause_stops"] is True
    pausing = hass.async_create_task(house.call("media_pause"))
    await _pass(hass, freezer, timedelta(seconds=6), patient=False)
    assert await _done_soon(pausing)
    assert await _done_soon(skipping)
    await pausing
    await skipping
    assert kitchen.cancelled == 1
    assert house.state.state == MediaPlayerState.IDLE
    assert house.state.attributes["queue_position"] == 2


async def test_a_speaker_inside_its_call_that_still_says_playing_at_the_end(
    hass: HomeAssistant, make_house: Any, sound: SoundServer, freezer: FrozenDateTimeFactory
) -> None:
    """The end of the call is the end of the track, though the speaker still says "playing".

    The speaker reported playing while the call ran, and the call lasted as
    long as the track: that is a whole track, long or short.
    """
    house, kitchen = await _inside_call_house(make_house)
    kitchen.ends_as = None
    await _soon(hass, house.play(house.album))
    await _pass(hass, freezer, WHOLE_TRACK, patient=False)
    kitchen.finish()
    await _settle()
    assert kitchen.state == MediaPlayerState.PLAYING
    assert [request[1] for request in kitchen.requests] == [house.track_1, house.track_2]

    await house.call("clear_playlist")
    kitchen.report(MediaPlayerState.IDLE)
    office = house.speakers["media_player.office"]
    office.inside_call = True
    office.ends_as = None
    _shorten(sound, 8)
    await house.call("select_source", source="Office")
    await _soon(hass, house.play(house.album))
    await _pass(hass, freezer, timedelta(seconds=8), patient=False)
    office.finish()
    await _settle()
    assert [request[1] for request in office.requests] == [house.track_1, house.track_2]


async def test_a_call_that_returns_early_ends_nothing_by_itself(
    hass: HomeAssistant, make_house: Any, freezer: FrozenDateTimeFactory
) -> None:
    """A guess about a speaker never ends a session. The plain rules do.

    A speaker not yet known to play inside its call returns after a minute,
    still saying "playing": no whole track, so nothing is concluded. It is
    followed like any other, and ends the session when it says it stopped.
    """
    house, kitchen = await _inside_call_house(make_house)
    kitchen.ends_as = None
    await _soon(hass, house.play(house.album))
    await _pass(hass, freezer, timedelta(seconds=60), patient=False)
    kitchen.finish()
    await _settle()
    assert house.state.state == MediaPlayerState.PLAYING
    assert len(kitchen.requests) == 1
    kitchen.report(MediaPlayerState.IDLE)
    await _settle()
    assert house.state.state == MediaPlayerState.IDLE
    assert len(kitchen.requests) == 1


async def test_a_call_that_returns_late_with_nothing_playing_is_looked_at_again(
    hass: HomeAssistant, make_house: Any, freezer: FrozenDateTimeFactory
) -> None:
    """Five seconds of playing, then silence, and the call returns much later.

    Too little to know the kind of speaker by, so nothing is concluded when
    the call returns. But nothing would ever look again either: the check
    that follows a track's start has long run. So one is set, and ends it.
    """
    house, kitchen = await _inside_call_house(make_house)
    kitchen.ends_as = None
    await _soon(hass, house.play(house.album))
    await _pass(hass, freezer, timedelta(seconds=5), patient=False)
    kitchen.report(MediaPlayerState.IDLE)
    await _settle()
    await _pass(hass, freezer, timedelta(seconds=40), patient=False)
    assert house.state.state == MediaPlayerState.BUFFERING
    kitchen.finish()
    await _settle()
    assert house.state.state == MediaPlayerState.BUFFERING
    assert house.state.attributes["pause_stops"] is False
    await _pass(hass, freezer, timedelta(seconds=11), patient=False)
    assert house.state.state == MediaPlayerState.IDLE
    assert len(kitchen.requests) == 1


async def test_a_speaker_that_no_longer_plays_inside_its_call_is_unlearned(
    hass: HomeAssistant, make_house: Any, freezer: FrozenDateTimeFactory
) -> None:
    """What was learned about a speaker is given up when it is seen to be otherwise."""
    house, kitchen = await _inside_call_house(make_house)
    kitchen.ends_as = MediaPlayerState.PAUSED
    await _soon(hass, house.play(house.album))
    await _pass(hass, freezer, WHOLE_TRACK, patient=False)
    # From here on it returns from the call as soon as it plays.
    kitchen.inside_call = False
    kitchen.finish()
    await _settle()
    assert len(kitchen.requests) == 2
    assert house.state.state == MediaPlayerState.PLAYING
    assert house.state.attributes["pause_stops"] is False
    await house.call("media_stop")
    assert house.state.state == MediaPlayerState.IDLE
    assert house.state.attributes["pause_stops"] is False


async def test_an_album_started_on_a_speaker_inside_its_call_that_was_playing(
    hass: HomeAssistant, make_house: Any, freezer: FrozenDateTimeFactory
) -> None:
    """The speaker plays its own music, and goes from "playing" straight to "playing".

    Its reports cannot be told from the music before, and count for
    nothing at first. Half a minute on, still inside its call and still
    playing, it is playing this track: the album goes on after it.
    """
    house, kitchen = await _inside_call_house(make_house)
    kitchen.ends_as = MediaPlayerState.PAUSED
    kitchen.report(MediaPlayerState.PLAYING, media_content_id="https://radio.example/stream")
    await _settle()
    playing = hass.async_create_task(house.play(house.album))
    await _settle()
    assert kitchen.state == MediaPlayerState.PLAYING
    assert not playing.done()
    await _pass(hass, freezer, timedelta(seconds=11), patient=False)
    assert await _done_soon(playing)
    await playing
    assert house.state.state == MediaPlayerState.PLAYING
    await _pass(hass, freezer, timedelta(seconds=31), patient=False)
    # The call lasts as long as the track: 200.5 seconds.
    await _pass(hass, freezer, timedelta(seconds=201 - 42), patient=False)
    kitchen.finish()
    await _settle()
    assert len(kitchen.requests) == 2
    assert house.state.attributes["queue_position"] == 2
    assert house.state.state == MediaPlayerState.PLAYING


async def test_stop_on_a_speaker_inside_its_call_that_was_playing_before(
    hass: HomeAssistant, make_house: Any, freezer: FrozenDateTimeFactory
) -> None:
    """Half a minute into its call the track counts as heard: Stop is said once, and nothing is watched."""
    house, kitchen = await _inside_call_house(make_house)
    kitchen.report(MediaPlayerState.PLAYING, media_content_id="https://radio.example/stream")
    await _settle()
    playing = hass.async_create_task(house.play(house.album))
    await _pass(hass, freezer, timedelta(seconds=11), patient=False)
    assert await _done_soon(playing)
    await playing
    await _pass(hass, freezer, timedelta(seconds=31), patient=False)
    await house.call("media_stop")
    assert kitchen.commands == ["stop"]
    assert house.state.state == MediaPlayerState.IDLE
    # Somebody's own music on that speaker right after is left alone.
    kitchen.report(MediaPlayerState.PLAYING, media_content_id="https://radio.example/stream")
    await _settle()
    assert kitchen.commands == ["stop"]


async def test_a_short_track_on_a_speaker_inside_its_call(
    hass: HomeAssistant, make_house: Any, sound: SoundServer, freezer: FrozenDateTimeFactory
) -> None:
    """A track over before an ordinary call would be given up still ends with its call."""
    _shorten(sound, 8)
    house, kitchen = await _inside_call_house(make_house)
    kitchen.ends_as = MediaPlayerState.PAUSED
    await _soon(hass, house.play(house.album))
    await _pass(hass, freezer, timedelta(seconds=8), patient=False)
    kitchen.finish()
    await _settle()
    assert [request[1] for request in kitchen.requests] == [house.track_1, house.track_2]
    assert house.state.attributes["queue_position"] == 2


async def test_a_short_track_that_never_starts_is_not_played(
    hass: HomeAssistant, make_house: Any, sound: SoundServer, freezer: FrozenDateTimeFactory
) -> None:
    """A track shorter than the tolerance does not count as played when none of it was."""
    _shorten(sound, 8)
    house = await make_house()
    kitchen = house.speakers["media_player.kitchen"]
    kitchen.plays = False
    await house.call("select_source", source="Kitchen")
    await house.play(house.album)
    await _pass(hass, freezer, timedelta(seconds=31))
    assert len(kitchen.requests) == 1
    assert house.state.state == MediaPlayerState.IDLE
    # Half of it played is not its end either; all of it is.
    kitchen.plays = True
    await house.call("media_play")
    await _pass(hass, freezer, timedelta(seconds=3))
    kitchen.report(MediaPlayerState.IDLE, volume_level=0.31)
    await _pass(hass, freezer, timedelta(seconds=31))
    assert len(kitchen.requests) == 2
    await house.call("media_play")
    await _pass(hass, freezer, timedelta(seconds=11))
    kitchen.report(MediaPlayerState.IDLE, volume_level=0.32)
    await hass.async_block_till_done()
    assert [request[1] for request in kitchen.requests][-1] == house.track_2


async def test_an_ordinary_speaker_that_is_slow_to_take_a_track(
    hass: HomeAssistant, make_house: Any, freezer: FrozenDateTimeFactory
) -> None:
    """A speaker that needs a while to accept a track is not dropped when it does.

    SOUND alone may take that long to prepare an address. The call is long,
    but the speaker plays after it, not during it.
    """
    house = await make_house()
    house.patient = False
    kitchen = house.speakers["media_player.kitchen"]
    kitchen.opens_slowly = True
    await house.call("select_source", source="Kitchen")
    playing = hass.async_create_task(house.play(house.album))
    await _pass(hass, freezer, timedelta(seconds=12), patient=False)
    assert await _done_soon(playing)
    await playing
    assert house.state.state == MediaPlayerState.BUFFERING
    kitchen.open()
    await _settle()
    assert house.state.state == MediaPlayerState.PLAYING
    # It is followed like any other from here: a whole track, then the next.
    kitchen.opens_slowly = False
    await _pass(hass, freezer, WHOLE_TRACK, patient=False)
    assert house.state.state == MediaPlayerState.PLAYING
    kitchen.report(MediaPlayerState.IDLE)
    await _settle()
    assert [request[1] for request in kitchen.requests] == [house.track_1, house.track_2]


async def test_a_speaker_whose_stop_breaks(hass: HomeAssistant, make_house: Any) -> None:
    """Whatever a speaker's own stop raises, the player's Stop still ends the session."""
    house = await make_house()
    kitchen = house.speakers["media_player.kitchen"]
    await house.call("select_source", source="Kitchen")
    await house.play(house.album)
    kitchen.stop_breaks = RuntimeError("the speaker fell over")
    await house.call("media_stop")
    assert kitchen.commands == ["stop"]
    assert house.state.state == MediaPlayerState.IDLE


async def test_a_chosen_speaker_that_is_no_longer_on_offer(
    hass: HomeAssistant, make_house: Any
) -> None:
    """A speaker left out under Configure is not the source, and is not played on.

    A source that is not in the list would leave a picker showing a speaker
    that is not the one in use.
    """
    house = await make_house(speakers=[Speaker("Kitchen"), Speaker("Office"), Speaker("Garage")])
    office = house.speakers["media_player.office"]
    await house.call("select_source", source="Office")
    hass.config_entries.async_update_entry(
        house.entry, options={CONF_SPEAKERS: ["media_player.kitchen", "media_player.garage"]}
    )
    await hass.async_block_till_done()
    assert house.state.attributes["source_list"] == ["Garage", "Kitchen"]
    assert "source" not in house.state.attributes
    assert "volume_level" not in house.state.attributes
    with pytest.raises(ServiceValidationError) as raised:
        await house.play(house.album)
    assert raised.value.translation_key == "no_speaker"
    assert not office.requests
    # It is remembered, and is the source again once it is back on offer.
    hass.config_entries.async_update_entry(house.entry, options={CONF_SPEAKERS: []})
    await hass.async_block_till_done()
    assert house.state.attributes["source"] == "Office"
    # With one speaker left on offer the music does not move there by
    # itself: it is another room. Chosen, it plays.
    hass.config_entries.async_update_entry(
        house.entry, options={CONF_SPEAKERS: ["media_player.garage"]}
    )
    await hass.async_block_till_done()
    with pytest.raises(ServiceValidationError) as raised:
        await house.play(house.track_1)
    assert raised.value.translation_key == "no_speaker"
    assert not house.speakers["media_player.garage"].requests
    await house.call("select_source", source="Garage")
    await house.play(house.track_1)
    assert len(house.speakers["media_player.garage"].requests) == 1


async def test_the_playing_speaker_is_taken_off_the_offer(
    hass: HomeAssistant, make_house: Any, freezer: FrozenDateTimeFactory
) -> None:
    """The track plays to its end there, and then the queue stops. Nothing moves rooms."""
    house = await make_house()
    kitchen = house.speakers["media_player.kitchen"]
    office = house.speakers["media_player.office"]
    await house.call("select_source", source="Kitchen")
    await house.play(house.album)
    hass.config_entries.async_update_entry(
        house.entry, options={CONF_SPEAKERS: ["media_player.office"]}
    )
    await hass.async_block_till_done()
    assert house.state.state == MediaPlayerState.PLAYING
    # Next is refused, and what plays is left as it is.
    with pytest.raises(ServiceValidationError) as raised:
        await house.call("media_next_track")
    assert raised.value.translation_key == "no_speaker"
    assert house.state.state == MediaPlayerState.PLAYING
    assert house.state.attributes["queue_position"] == 1
    # At the end of the track the queue stops, and is not left "buffering".
    await _finish(hass, freezer, kitchen)
    assert len(kitchen.requests) == 1
    assert not office.requests
    assert house.state.state == MediaPlayerState.IDLE
    # Stop still reaches the speaker it was sent to.
    kitchen.report(MediaPlayerState.PLAYING)
    await house.call("media_stop")
    assert kitchen.commands == ["stop"]


async def test_no_update_listener(hass: HomeAssistant, make_house: Any) -> None:
    """The player hears of changed options without an update listener.

    Home Assistant takes an update listener for a wish to reload the entry
    oneself, and warns in the log when a key is entered under Reconfigure.
    """
    house = await make_house()
    assert house.entry.update_listeners == []


async def test_a_track_queued_twice_survives_a_shuffle(
    hass: HomeAssistant, make_house: Any
) -> None:
    """Shuffling keeps every place in the queue, also when one track fills two."""
    house = await make_house()
    await house.call("select_source", source="Kitchen")
    await house.play(house.album)
    await house.play(house.track_1, enqueue="add")
    assert house.state.attributes["queue_size"] == 3
    await house.call("shuffle_set", shuffle=True)
    assert house.state.attributes["queue_size"] == 3
    assert house.state.attributes["media_title"] == "Feel"


async def test_another_servers_library_is_refused(
    hass: HomeAssistant, make_house: Any, sound: SoundServer
) -> None:
    """A place in another server's library is not asked of this one."""
    house = await make_house()
    kitchen = house.speakers["media_player.kitchen"]
    await house.call("select_source", source="Kitchen")
    cabin = MockConfigEntry(
        domain=DOMAIN,
        title="SOUND (cabin)",
        data={"url": f"{BASE_URL}/cabin", "key_scope": SCOPE_NONE},
    )
    sound.route("/cabin/health", "open", load("health"))
    sound.route("/cabin/api/library/generation", "open", load("generation"))
    cabin.add_to_hass(hass)
    assert await hass.config_entries.async_setup(cabin.entry_id)
    await hass.async_block_till_done()
    theirs = "/".join(
        [f"media-source://{DOMAIN}", cabin.entry_id, "album", "Big%20Star", "%231%20Record"]
    )
    before = _library_calls(sound)
    with pytest.raises(ServiceValidationError) as raised:
        await house.play(theirs)
    assert raised.value.translation_key == "another_server"
    player = hass.data["media_player"].get_entity(house.player)
    with pytest.raises(BrowseError) as browsing:
        await player.async_browse_media("music", theirs)
    assert browsing.value.translation_key == "another_server"
    assert _library_calls(sound) == before
    assert not kitchen.requests
    # An address whose server is gone, as in an old automation, means this one.
    gone = "/".join([f"media-source://{DOMAIN}", "01GONE", "album", "Big%20Star", "%231%20Record"])
    await house.play(gone)
    assert len(kitchen.requests) == 1


# A speaker like a Roku: reports when asked, no Stop, a pause that toggles.


async def _polled_house(make_house: Any) -> tuple[House, PolledSpeaker]:
    """Return a house whose den has a speaker like a Roku, chosen."""
    house = await make_house(speakers=[PolledSpeaker("Den"), Speaker("Office")])
    house.patient = False
    den = house.speakers["media_player.den"]
    await house.call("select_source", source="Den")
    return house, den


async def _play_on(den: PolledSpeaker) -> None:
    """Let a track that was launched load, play, and be reported."""
    den.device = "playing"
    den.poll()
    await _settle()


async def test_next_while_a_polled_speaker_reports_the_track_before(
    hass: HomeAssistant, make_house: Any, freezer: FrozenDateTimeFactory
) -> None:
    """A "playing" that comes while the next track is being sent may be the old track.

    The speaker plays track 1. Next is pressed, and one of its reports lands
    inside the play call, still saying "playing". Then the call returns and
    the speaker shows nothing playing while the new track loads. That is no
    end of anything: the player keeps its hold, and the queue goes on.
    """
    house, den = await _polled_house(make_house)
    await house.play(house.album)
    await _play_on(den)
    assert house.state.state == MediaPlayerState.PLAYING
    await _pass(hass, freezer, timedelta(seconds=60), patient=False)
    await house.call("repeat_set", repeat="all")

    den.slow = True
    skipping = hass.async_create_task(house.call("media_next_track"))
    await _settle()
    den.poll()
    await _settle()
    # A long call at that, as when SOUND is slow with the address.
    await _pass(hass, freezer, timedelta(seconds=12), patient=False)
    den.poll()
    await _settle()
    den.let_go()
    assert await _done_soon(skipping)
    await skipping
    await _settle()
    den.poll()
    await _settle()
    assert den.state == MediaPlayerState.ON
    assert house.state.state == MediaPlayerState.BUFFERING
    assert house.state.attributes["queue_position"] == 2
    assert house.state.attributes["pause_stops"] is False

    await _play_on(den)
    assert house.state.state == MediaPlayerState.PLAYING
    # The speaker was not taken for one that plays inside its call: the
    # track is followed by its reports, to its end, and the next is sent.
    await _pass(hass, freezer, WHOLE_TRACK, patient=False)
    den.device = "idle"
    den.poll()
    await _settle()
    assert [request[1] for request in den.requests] == [
        house.track_1,
        house.track_2,
        house.track_1,
    ]
    assert den.keys == 0


async def test_stop_while_a_track_is_being_sent_to_a_speaker_with_no_stop(
    hass: HomeAssistant, make_house: Any, freezer: FrozenDateTimeFactory
) -> None:
    """Its pause is a key that toggles: pressed once, and only when it is seen playing."""
    house, den = await _polled_house(make_house)
    den.slow = True
    playing = hass.async_create_task(house.play(house.album))
    await _settle()
    stopping = hass.async_create_task(house.call("media_stop"))
    await _settle()
    den.let_go()
    assert await _done_soon(stopping)
    assert await _done_soon(playing)
    await stopping
    await playing
    # Nothing was pressed while the track was being sent, nor right after:
    # what the key would do then cannot be known.
    assert den.commands == []
    assert house.state.state == MediaPlayerState.IDLE
    den.poll()
    await _settle()
    assert den.state == MediaPlayerState.ON
    assert den.commands == []
    # The track starts after all. Seen playing, it is paused: one press.
    await _play_on(den)
    assert den.keys == 1
    assert den.device == "paused"
    # A report that still says "playing" proves nothing: it may have been
    # on its way before the key was pressed. The key is not pressed again.
    den.stale_report()
    await _settle()
    assert den.state == MediaPlayerState.PLAYING
    assert den.keys == 1
    den.poll()
    await _settle()
    assert den.state == MediaPlayerState.PAUSED
    # After a while the speaker is left alone, whatever it plays.
    await _pass(hass, freezer, timedelta(seconds=20), patient=False)
    await _play_on(den)
    assert den.keys == 1
    assert den.device == "playing"
    assert house.state.state == MediaPlayerState.IDLE


async def test_stop_while_the_next_track_is_being_sent_to_a_speaker_with_no_stop(
    hass: HomeAssistant, make_house: Any
) -> None:
    """Its report says "playing", of the track before. The key is not pressed on that.

    Pressed while the new track loads, the key would do nothing, or pause
    and start again: nobody can know. The speaker is paused when it is
    seen playing the new track.
    """
    house, den = await _polled_house(make_house)
    await house.play(house.album)
    await _play_on(den)
    den.slow = True
    skipping = hass.async_create_task(house.call("media_next_track"))
    await _settle()
    stopping = hass.async_create_task(house.call("media_stop"))
    await _settle()
    den.let_go()
    for task in (skipping, stopping):
        assert await _done_soon(task)
        await task
    await _settle()
    assert den.device == "loading"
    assert den.keys == 0
    assert den.commands == []
    await _play_on(den)
    assert den.keys == 1
    assert den.device == "paused"


async def test_a_report_before_a_track_is_sent_counts_for_nothing(
    hass: HomeAssistant, make_house: Any
) -> None:
    """Next, and Next again while the first is still being sent.

    The second track waits its turn. A report that comes meanwhile cannot
    be of it: it has not been sent. Taken for it, a Stop that follows would
    press the key on that report while the track loads, and watch for
    nothing.
    """
    house, den = await _polled_house(make_house)
    await house.play(house.album)
    await _play_on(den)
    await house.call("repeat_set", repeat="all")
    den.slow = True
    first = hass.async_create_task(house.call("media_next_track"))
    await _settle()
    second = hass.async_create_task(house.call("media_next_track"))
    await _settle()
    den.poll()
    await _settle()
    assert den.state == MediaPlayerState.PLAYING
    assert house.state.state == MediaPlayerState.BUFFERING
    assert house.state.attributes["pause_stops"] is True
    den.let_go()
    await _settle()
    den.let_go()
    for task in (first, second):
        assert await _done_soon(task)
        await task
    assert len(den.requests) == 3
    await house.call("media_stop")
    assert den.device == "loading"
    assert den.keys == 0
    await _play_on(den)
    assert den.keys == 1
    assert den.device == "paused"


async def test_a_track_heard_playing_is_stopped_at_once_and_not_watched(
    hass: HomeAssistant, make_house: Any
) -> None:
    """Once the speaker was seen loading and then playing, the track is known to be on.

    Stop pauses it there and then. What the speaker does afterwards is
    somebody else's business: started again on the speaker itself, it plays.
    """
    house, den = await _polled_house(make_house)
    await house.play(house.album)
    await _play_on(den)
    await house.call("media_next_track")
    den.poll()
    await _settle()
    assert den.state == MediaPlayerState.ON
    await _play_on(den)
    await house.call("media_stop")
    assert den.keys == 1
    assert den.device == "paused"
    den.poll()
    await _settle()
    await _play_on(den)
    assert den.keys == 1
    assert den.device == "playing"


async def test_a_speaker_that_never_stopped_between_tracks_is_heard_in_the_end(
    hass: HomeAssistant, make_house: Any, freezer: FrozenDateTimeFactory
) -> None:
    """From one track straight to the next, "playing" all along: after a while it is the new one."""
    house, den = await _polled_house(make_house)
    await house.play(house.album)
    await _play_on(den)
    await house.call("media_next_track")
    await _play_on(den)
    await _pass(hass, freezer, timedelta(seconds=31), patient=False)
    await house.call("media_stop")
    assert den.keys == 1
    assert den.device == "paused"
    den.poll()
    await _settle()
    await _play_on(den)
    assert den.keys == 1


async def test_stop_on_a_speaker_with_no_stop_that_is_paused(
    hass: HomeAssistant, make_house: Any
) -> None:
    """A speaker that shows as paused is told nothing: its pause may start it again."""
    house, den = await _polled_house(make_house)
    await house.play(house.album)
    await _play_on(den)
    await house.call("media_pause")
    den.poll()
    await _settle()
    assert den.state == MediaPlayerState.PAUSED
    assert den.commands == ["pause"]
    await house.call("media_stop")
    assert den.commands == ["pause"]
    assert den.device == "paused"
    assert house.state.state == MediaPlayerState.IDLE


async def test_a_pause_pressed_too_early_is_pressed_again(
    hass: HomeAssistant, make_house: Any
) -> None:
    """The first "playing" after a stop may be the last of the track before.

    The key pauses that, and the new track starts regardless. Seen loading
    and then playing again, the speaker is paused once more: that report
    cannot be from before the key was pressed.
    """
    house, den = await _polled_house(make_house)
    await house.play(house.album)
    await _play_on(den)
    den.slow = True
    den.lingers = True
    skipping = hass.async_create_task(house.call("media_next_track"))
    await _settle()
    stopping = hass.async_create_task(house.call("media_stop"))
    await _settle()
    assert den.keys == 0
    den.let_go()
    for task in (skipping, stopping):
        assert await _done_soon(task)
        await task
    await _settle()
    # Asked what it does, it still plays: the track before. Paused.
    assert den.keys == 1
    assert den.device == "paused"
    # Now the new track loads, and plays.
    den.device = "loading"
    den.poll()
    await _settle()
    assert den.keys == 1
    await _play_on(den)
    assert den.keys == 2
    assert den.device == "paused"
    assert house.state.state == MediaPlayerState.IDLE


async def test_stop_on_a_speaker_that_plays_but_has_not_said_so(
    hass: HomeAssistant, make_house: Any
) -> None:
    """A speaker asked only now and then is asked at once, not at its next turn."""
    house, den = await _polled_house(make_house)
    await house.play(house.album)
    den.device = "playing"
    assert den.state != MediaPlayerState.PLAYING
    await house.call("media_stop")
    assert den.keys == 1
    assert den.device == "paused"
    assert house.state.state == MediaPlayerState.IDLE


async def test_stop_on_a_speaker_with_no_stop_that_is_playing(
    hass: HomeAssistant, make_house: Any
) -> None:
    """Seen playing, it is paused with one press. A second Stop presses nothing."""
    house, den = await _polled_house(make_house)
    await house.play(house.album)
    await _play_on(den)
    await house.call("media_stop")
    assert den.keys == 1
    assert den.device == "paused"
    assert house.state.state == MediaPlayerState.IDLE
    # Its report still says "playing" until it is asked again.
    await house.call("media_stop")
    assert den.keys == 1
    # And a speaker that is not playing is not pressed at all.
    den.poll()
    await _settle()
    await house.play(house.album)
    den.poll()
    await _settle()
    assert den.state == MediaPlayerState.ON
    await house.call("media_stop")
    assert den.keys == 1


async def test_stop_right_after_next_on_a_speaker_with_no_stop(
    hass: HomeAssistant, make_house: Any
) -> None:
    """Its last report still says "playing", but that was the track before.

    The key is not pressed on the strength of it: while the new track loads
    the key does nothing, and the track would then play on with nobody
    watching. It is pressed when the speaker is next seen playing.
    """
    house, den = await _polled_house(make_house)
    await house.play(house.album)
    await _play_on(den)
    await house.call("media_next_track")
    assert den.device == "loading"
    assert den.state == MediaPlayerState.PLAYING
    await house.call("media_stop")
    assert den.keys == 0
    assert house.state.state == MediaPlayerState.IDLE
    den.poll()
    await _settle()
    assert den.keys == 0
    await _play_on(den)
    assert den.keys == 1
    assert den.device == "paused"


async def test_a_stop_that_cannot_get_through_is_taken_back(
    hass: HomeAssistant, make_house: Any, freezer: FrozenDateTimeFactory
) -> None:
    """The stop itself has a time limit, and a stop that waited is not said late.

    This speaker takes one command at a time, so the stop waits behind the
    play call that is still running. The player does not wait with it for
    ever, and does not leave it to go off whenever the speaker is free.
    """
    house, kitchen = await _inside_call_house(make_house)
    kitchen.inside_call = False
    kitchen.serial = True
    kitchen.opens_slowly = True
    playing = hass.async_create_task(house.play(house.album))
    await _settle()
    stopping = hass.async_create_task(house.call("media_stop"))
    await _settle()
    # Waiting behind the play call: it has not reached the speaker.
    assert kitchen.commands == []
    await _pass(hass, freezer, timedelta(seconds=6), patient=False)
    assert kitchen.commands == []
    await _pass(hass, freezer, timedelta(seconds=6), patient=False)
    assert await _done_soon(stopping)
    assert await _done_soon(playing)
    await stopping
    await playing
    # The call was cancelled, and then the speaker, free again, was told once.
    assert kitchen.cancelled == 1
    assert kitchen.commands == ["stop"]
    assert house.state.state == MediaPlayerState.IDLE


async def test_a_track_that_starts_after_the_stop_is_stopped_on_sight(
    hass: HomeAssistant, make_house: Any, freezer: FrozenDateTimeFactory
) -> None:
    """A cancel does not reach every speaker: the track may start yet.

    For a while after such a stop the speaker is watched, and stopped once
    when it starts. Later, what it plays is somebody else's business.
    """
    house, kitchen = await _inside_call_house(make_house)
    kitchen.inside_call = False
    kitchen.opens_slowly = True
    kitchen.ignores_cancel = True
    playing = hass.async_create_task(house.play(house.album))
    await _settle()
    stopping = hass.async_create_task(house.call("media_stop"))
    await _pass(hass, freezer, timedelta(seconds=6), patient=False)
    assert await _done_soon(stopping)
    assert await _done_soon(playing)
    await stopping
    await playing
    assert kitchen.cancelled == 1
    assert kitchen.commands == ["stop", "stop"]
    kitchen.start_late()
    await _settle()
    assert kitchen.commands == ["stop", "stop", "stop"]
    assert kitchen.state == MediaPlayerState.IDLE
    assert house.state.state == MediaPlayerState.IDLE
    # After the watch is over, a speaker that plays is left alone.
    await _pass(hass, freezer, timedelta(seconds=16), patient=False)
    kitchen.report(MediaPlayerState.PLAYING, media_content_id="https://radio.example/stream")
    await _settle()
    assert kitchen.commands == ["stop", "stop", "stop"]


async def test_a_speaker_that_plays_on_after_a_stop_and_a_cancel_is_stopped_again(
    hass: HomeAssistant, make_house: Any, freezer: FrozenDateTimeFactory
) -> None:
    """The track was heard playing, the stop was taken, and the call would not end.

    A call that had to be cancelled leaves it open what the speaker does.
    It is told again, and once more when it next reports playing.
    """
    house, kitchen = await _inside_call_house(make_house)
    kitchen.deaf = True
    kitchen.ignores_cancel = True
    await _soon(hass, house.play(house.album))
    assert house.state.state == MediaPlayerState.PLAYING
    stopping = hass.async_create_task(house.call("media_stop"))
    await _pass(hass, freezer, timedelta(seconds=6), patient=False)
    assert await _done_soon(stopping)
    await stopping
    assert kitchen.cancelled == 1
    assert kitchen.commands == ["stop", "stop"]
    assert kitchen.state == MediaPlayerState.PLAYING
    kitchen.deaf = False
    kitchen.report(MediaPlayerState.PLAYING, media_position=30)
    await _settle()
    assert kitchen.commands == ["stop", "stop", "stop"]
    assert kitchen.state == MediaPlayerState.IDLE


async def test_play_while_a_stop_is_still_at_work(
    hass: HomeAssistant, make_house: Any, freezer: FrozenDateTimeFactory
) -> None:
    """Stop, and Play before the Stop is through: the last one wins.

    The Stop still waits for the speaker to let go of a track it has not
    played yet, and will watch for that track when it is done. The track
    Play then sends is not that one, and must not be stopped on sight.
    """
    house, kitchen = await _inside_call_house(make_house)
    kitchen.inside_call = False
    kitchen.opens_slowly = True
    playing = hass.async_create_task(house.play(house.album))
    await _settle()
    stopping = hass.async_create_task(house.call("media_stop"))
    await _settle()
    again = hass.async_create_task(house.call("media_play"))
    await _settle()
    assert not stopping.done()
    assert not again.done()
    kitchen.opens_slowly = False
    await _pass(hass, freezer, timedelta(seconds=6), patient=False)
    for task in (playing, stopping, again):
        assert await _done_soon(task)
        await task
    await _settle()
    assert kitchen.cancelled == 1
    assert len(kitchen.requests) == 2
    assert kitchen.commands == ["stop", "stop"]
    assert kitchen.state == MediaPlayerState.PLAYING
    assert house.state.state == MediaPlayerState.PLAYING


async def test_a_new_track_is_not_stopped_on_sight(
    hass: HomeAssistant, make_house: Any, freezer: FrozenDateTimeFactory
) -> None:
    """Play right after such a stop: the watch must not stop the new track."""
    house, kitchen = await _inside_call_house(make_house)
    kitchen.inside_call = False
    kitchen.opens_slowly = True
    playing = hass.async_create_task(house.play(house.album))
    await _settle()
    stopping = hass.async_create_task(house.call("media_stop"))
    await _pass(hass, freezer, timedelta(seconds=6), patient=False)
    for task in (playing, stopping):
        assert await _done_soon(task)
        await task
    stops = len(kitchen.commands)
    kitchen.opens_slowly = False
    await house.call("media_play")
    assert kitchen.state == MediaPlayerState.PLAYING
    assert house.state.state == MediaPlayerState.PLAYING
    assert len(kitchen.commands) == stops


async def test_stop_reaches_the_speaker_that_last_got_a_track(
    hass: HomeAssistant, make_house: Any, freezer: FrozenDateTimeFactory
) -> None:
    """When the player has let go of a speaker by mistake, Stop still stops it.

    The speaker did not start within the time it gets, so the track was
    given up. It starts after all. No track is followed, yet the player's
    Stop is the way to silence it.
    """
    house = await make_house()
    kitchen = house.speakers["media_player.kitchen"]
    kitchen.plays = False
    await house.call("select_source", source="Kitchen")
    await house.play(house.album)
    await _pass(hass, freezer, timedelta(seconds=31))
    assert house.state.state == MediaPlayerState.IDLE
    kitchen.report(MediaPlayerState.PLAYING, media_content_id=kitchen.addresses[0])
    await hass.async_block_till_done()
    await house.call("media_stop")
    assert kitchen.commands == ["stop"]
    assert kitchen.state == MediaPlayerState.IDLE
    # Told once: a second Stop has nothing left to reach.
    await house.call("media_stop")
    assert kitchen.commands == ["stop"]


async def test_choosing_another_speaker_with_nothing_playing_leaves_the_old_one_alone(
    hass: HomeAssistant, make_house: Any, freezer: FrozenDateTimeFactory
) -> None:
    """What the old speaker plays by then may be anybody's. The hold on it ends there."""
    house = await make_house()
    kitchen = house.speakers["media_player.kitchen"]
    office = house.speakers["media_player.office"]
    kitchen.plays = False
    await house.call("select_source", source="Kitchen")
    await house.play(house.album)
    await _pass(hass, freezer, timedelta(seconds=31))
    assert house.state.state == MediaPlayerState.IDLE
    # Hours later the kitchen plays a film. Another speaker is picked.
    kitchen.report(MediaPlayerState.PLAYING, media_content_id="https://films.example/stream")
    await hass.async_block_till_done()
    await house.call("select_source", source="Office")
    assert kitchen.commands == []
    assert kitchen.state == MediaPlayerState.PLAYING
    # Nothing was playing, so nothing moves. And Stop no longer reaches it.
    assert not office.requests
    await house.call("media_stop")
    assert kitchen.commands == []
    assert office.commands == []


async def test_a_queue_played_through_leaves_the_speaker_alone(
    hass: HomeAssistant, make_house: Any, freezer: FrozenDateTimeFactory
) -> None:
    """After the last track the speaker is nobody's: Stop on the player does not reach it."""
    house = await make_house()
    kitchen = house.speakers["media_player.kitchen"]
    await house.call("select_source", source="Kitchen")
    await house.play(house.track_1)
    await _finish(hass, freezer, kitchen)
    assert house.state.state == MediaPlayerState.IDLE
    kitchen.report(MediaPlayerState.PLAYING, media_content_id="https://radio.example/stream")
    await hass.async_block_till_done()
    await house.call("media_stop")
    assert kitchen.commands == []


async def test_two_changes_of_speaker_at_once(hass: HomeAssistant, make_house: Any) -> None:
    """The last speaker chosen gets the track, also when the first move is still under way."""
    house, kitchen = await _inside_call_house(make_house)
    office = house.speakers["media_player.office"]
    await _soon(hass, house.play(house.album))

    first = hass.async_create_task(house.call("select_source", source="Office"))
    second = hass.async_create_task(house.call("select_source", source="Kitchen"))
    third = hass.async_create_task(house.call("select_source", source="Office"))
    for task in (first, second, third):
        assert await _done_soon(task)
        await task
    assert kitchen.commands == ["stop"]
    assert [request[1] for request in office.requests] == [house.track_1]
    assert len(kitchen.requests) == 1
    assert house.state.attributes["source"] == "Office"
    assert house.state.state == MediaPlayerState.PLAYING


async def test_stop_while_sound_is_asked_for_an_album(
    hass: HomeAssistant, make_house: Any, sound: SoundServer
) -> None:
    """SOUND may take a while over an album's tracks. A Stop meanwhile is the later command."""
    house = await make_house()
    house.patient = False
    kitchen = house.speakers["media_player.kitchen"]
    await house.call("select_source", source="Kitchen")
    answer = asyncio.Event()

    async def _slowly(url: Any, key: str | None) -> Any:
        await answer.wait()
        return load("album_tracks")

    sound.route(ALBUM_TRACKS, "playback", _slowly)
    playing = hass.async_create_task(house.play(house.album))
    await _settle()
    await house.call("media_stop")
    answer.set()
    assert await _done_soon(playing)
    await playing
    assert not kitchen.requests
    assert house.state.state == MediaPlayerState.IDLE
    assert house.state.attributes["queue_size"] == 0


async def test_of_two_albums_asked_for_the_second_plays(
    hass: HomeAssistant, make_house: Any, sound: SoundServer
) -> None:
    """Also when SOUND answers the first one first: the last command wins."""
    house = await make_house()
    house.patient = False
    kitchen = house.speakers["media_player.kitchen"]
    await house.call("select_source", source="Kitchen")
    answers = [asyncio.Event(), asyncio.Event()]
    asked = 0

    async def _slowly(url: Any, key: str | None) -> Any:
        nonlocal asked
        mine = asked
        asked += 1
        await answers[mine].wait()
        album = load("album_tracks")
        if mine == 0:
            return album
        # The second answer is told from the first by its single track.
        only = [track for track in album["tracks"] if track["trackNumber"] == 2]
        return {**album, "tracks": only}

    sound.route(ALBUM_TRACKS, "playback", _slowly)
    first = hass.async_create_task(house.play(house.album))
    await _settle()
    second = hass.async_create_task(house.play(house.album))
    await _settle()
    answers[0].set()
    assert await _done_soon(first)
    await first
    assert not kitchen.requests
    answers[1].set()
    assert await _done_soon(second)
    await second
    assert [request[1] for request in kitchen.requests] == [house.track_2]
    assert house.state.attributes["queue_size"] == 1


async def test_a_start_that_gave_way_to_a_play_that_came_to_nothing(
    hass: HomeAssistant, make_house: Any, sound: SoundServer, freezer: FrozenDateTimeFactory
) -> None:
    """Next is still freeing the speaker when an album is asked for, and SOUND is down.

    Next gave way to the album, as the earlier command does. The album
    never came. The track Next was about to send must not stay "buffering".
    """
    house = await make_house()
    house.patient = False
    kitchen = house.speakers["media_player.kitchen"]
    kitchen.opens_slowly = True
    await house.call("select_source", source="Kitchen")
    playing = hass.async_create_task(house.play(house.album))
    await _settle()
    skipping = hass.async_create_task(house.call("media_next_track"))
    await _settle()
    assert house.state.attributes["queue_position"] == 2
    sound.down = True
    with pytest.raises(HomeAssistantError):
        await house.play(house.album)
    sound.down = False
    await _pass(hass, freezer, timedelta(seconds=6), patient=False)
    for task in (playing, skipping):
        assert await _done_soon(task)
        await task
    assert house.state.state == MediaPlayerState.IDLE
    assert len(kitchen.requests) == 1


async def test_a_speaker_that_fails_in_its_own_way_stops_the_queue(
    hass: HomeAssistant, make_house: Any, freezer: FrozenDateTimeFactory
) -> None:
    """Whatever a speaker raises when the next track is sent, the queue just stops."""
    house = await make_house()
    kitchen = house.speakers["media_player.kitchen"]
    await house.call("select_source", source="Kitchen")
    await house.play(house.album)
    kitchen.fails = OSError("the speaker went away")
    await _finish(hass, freezer, kitchen)
    assert len(kitchen.requests) == 2
    assert house.state.state == MediaPlayerState.IDLE
    assert house.state.attributes["queue_position"] == 2


async def test_a_command_that_waits_is_called_off_when_the_server_is_removed(
    hass: HomeAssistant, make_house: Any, freezer: FrozenDateTimeFactory
) -> None:
    """A Next that waits for the speaker must not go on from a player that is gone."""
    house, kitchen = await _inside_call_house(make_house)
    kitchen.opens_slowly = True
    playing = hass.async_create_task(house.play(house.album))
    await _settle()
    skipping = hass.async_create_task(house.call("media_next_track"))
    await _settle()
    unloading = hass.async_create_task(hass.config_entries.async_unload(house.entry.entry_id))
    await _pass(hass, freezer, timedelta(seconds=6), patient=False)
    await _pass(hass, freezer, timedelta(seconds=6), patient=False)
    kitchen.release()
    for task in (playing, skipping, unloading):
        assert await _done_soon(task)
    assert await unloading
    await _pass(hass, freezer, timedelta(minutes=5), patient=False)
    assert len(kitchen.requests) == 1


async def test_a_removed_player_starts_nothing(hass: HomeAssistant, make_house: Any) -> None:
    """Whatever still reaches a player whose server was removed, no track is sent."""
    house = await make_house()
    kitchen = house.speakers["media_player.kitchen"]
    await house.call("select_source", source="Kitchen")
    await house.play(house.album)
    await house.call("media_stop")
    player = hass.data["media_player"].get_entity(house.player)
    assert player is not None
    assert await hass.config_entries.async_unload(house.entry.entry_id)
    await hass.async_block_till_done()
    await player.async_media_play()
    await player.async_media_next_track()
    await hass.async_block_till_done()
    assert len(kitchen.requests) == 1


async def test_the_queue_moving_on_does_not_call_off_an_album_that_was_asked_for(
    hass: HomeAssistant, make_house: Any, sound: SoundServer, freezer: FrozenDateTimeFactory
) -> None:
    """While SOUND is asked for an album, the track that plays may end.

    The next track of the old queue starts by itself. That is no command of
    anybody's: the album that was asked for still starts when SOUND answers.
    """
    house = await make_house()
    house.patient = False
    kitchen = house.speakers["media_player.kitchen"]
    await house.call("select_source", source="Kitchen")
    await house.play(house.album)
    # The track has ten seconds to go when the album is asked for again.
    await _pass(hass, freezer, WHOLE_TRACK - timedelta(seconds=10), patient=False)
    answer = asyncio.Event()

    async def _slowly(url: Any, key: str | None) -> Any:
        await answer.wait()
        return load("album_tracks")

    sound.route(ALBUM_TRACKS, "playback", _slowly)
    asking = hass.async_create_task(house.play(house.album))
    await _settle()
    await _pass(hass, freezer, timedelta(seconds=10), patient=False)
    kitchen.report(MediaPlayerState.IDLE)
    await _settle()
    assert len(kitchen.requests) == 2
    assert house.state.attributes["queue_position"] == 2
    answer.set()
    assert await _done_soon(asking)
    await asking
    assert len(kitchen.requests) == 3
    assert kitchen.requests[2] == kitchen.requests[0]
    assert house.state.attributes["queue_position"] == 1


async def test_a_play_that_was_called_off_shows_no_failure(
    hass: HomeAssistant, make_house: Any
) -> None:
    """Its call may end with an error when the speaker is stopped. Nobody asked for that track any more."""
    house, kitchen = await _inside_call_house(make_house)
    kitchen.plays = False
    kitchen.breaks = HomeAssistantError("the connection was lost")
    playing = hass.async_create_task(house.play(house.album))
    await _settle()
    assert not playing.done()
    await house.call("media_stop")
    assert await _done_soon(playing)
    await playing
    assert house.state.state == MediaPlayerState.IDLE


async def test_a_play_whose_caller_gives_up_is_still_followed(
    hass: HomeAssistant, make_house: Any, freezer: FrozenDateTimeFactory
) -> None:
    """A script that asked for an album may be stopped while the speaker takes the track.

    The track is on the speaker all the same. It is followed, and the next
    one is sent at its end.
    """
    house = await make_house()
    house.patient = False
    kitchen = house.speakers["media_player.kitchen"]
    kitchen.opens_slowly = True
    await house.call("select_source", source="Kitchen")
    playing = hass.async_create_task(house.play(house.album))
    await _settle()
    playing.cancel()
    await _settle()
    assert playing.cancelled()
    kitchen.open()
    await _settle()
    assert house.state.state == MediaPlayerState.PLAYING
    kitchen.opens_slowly = False
    await _pass(hass, freezer, WHOLE_TRACK, patient=False)
    kitchen.report(MediaPlayerState.IDLE)
    await _settle()
    assert len(kitchen.requests) == 2
    assert house.state.attributes["queue_position"] == 2


async def test_a_short_stay_inside_a_call_teaches_nothing(
    hass: HomeAssistant, make_house: Any, freezer: FrozenDateTimeFactory
) -> None:
    """Three seconds of playing inside a call do not make a speaker one of that kind.

    Many speakers report playing a moment before their call returns. Taken
    for one that plays inside its call, such a speaker would lose its next
    track whenever it is slow to take it.
    """
    house, kitchen = await _inside_call_house(make_house)
    await _soon(hass, house.play(house.album))
    await _pass(hass, freezer, timedelta(seconds=3), patient=False)
    # Next ends that call. The speaker takes the next track slowly, without
    # a word, and returns before it plays.
    kitchen.inside_call = False
    kitchen.plays = False
    kitchen.opens_slowly = True
    skipping = hass.async_create_task(house.call("media_next_track"))
    await _settle()
    await _pass(hass, freezer, timedelta(seconds=12), patient=False)
    assert await _done_soon(skipping)
    await skipping
    kitchen.open()
    await _settle()
    assert house.state.state == MediaPlayerState.BUFFERING
    assert house.state.attributes["pause_stops"] is False
    kitchen.report(MediaPlayerState.PLAYING)
    await _settle()
    assert house.state.state == MediaPlayerState.PLAYING
    assert house.state.attributes["queue_position"] == 2


async def test_something_else_on_the_speaker_ends_the_session(
    hass: HomeAssistant, make_house: Any, freezer: FrozenDateTimeFactory
) -> None:
    """When somebody plays something else on the speaker, the queue lets go of it."""
    house = await make_house()
    kitchen = house.speakers["media_player.kitchen"]
    await house.call("select_source", source="Kitchen")
    await house.play(house.album)
    await _pass(hass, freezer, timedelta(seconds=30))
    kitchen.report(MediaPlayerState.PLAYING, media_content_id="https://radio.example/stream")
    await hass.async_block_till_done()
    assert house.state.state == MediaPlayerState.IDLE
    # It is theirs now: Stop on the player does not reach it.
    await house.call("media_stop")
    assert kitchen.commands == []
    # When that ends, however long it played, our next track must not start.
    await _finish(hass, freezer, kitchen)
    assert len(kitchen.requests) == 1


async def test_a_speaker_that_names_no_address_of_ours_is_trusted(
    hass: HomeAssistant, make_house: Any, freezer: FrozenDateTimeFactory
) -> None:
    """A speaker that plays through a server of its own still gets the next track."""
    house = await make_house()
    kitchen = house.speakers["media_player.kitchen"]
    kitchen.plays = False
    await house.call("select_source", source="Kitchen")
    await house.play(house.album)
    kitchen.report(MediaPlayerState.PLAYING, media_content_id="library://track/42")
    await hass.async_block_till_done()
    assert house.state.state == MediaPlayerState.PLAYING
    await _finish(hass, freezer, kitchen)
    assert len(kitchen.requests) == 2


async def test_a_pause_does_not_count_as_playing(
    hass: HomeAssistant, make_house: Any, freezer: FrozenDateTimeFactory
) -> None:
    """Only the time the speaker reports playing counts towards the end of a track."""
    house = await make_house()
    kitchen = house.speakers["media_player.kitchen"]
    await house.call("select_source", source="Kitchen")
    await house.play(house.album)
    await _pass(hass, freezer, timedelta(seconds=20))
    await house.call("media_pause")
    assert kitchen.commands == ["pause"]
    assert house.state.state == MediaPlayerState.PAUSED
    # A long pause, then stopped on the speaker: 20 seconds were played.
    await _pass(hass, freezer, timedelta(minutes=10))
    kitchen.report(MediaPlayerState.IDLE)
    await hass.async_block_till_done()
    assert len(kitchen.requests) == 1
    assert house.state.state == MediaPlayerState.IDLE


async def test_stop_starts_nothing(
    hass: HomeAssistant, make_house: Any, freezer: FrozenDateTimeFactory
) -> None:
    """Stop stops the speaker, even at the very end of a track."""
    house = await make_house()
    kitchen = house.speakers["media_player.kitchen"]
    await house.call("select_source", source="Kitchen")
    await house.play(house.album)
    await _pass(hass, freezer, WHOLE_TRACK)
    await house.call("media_stop")
    assert kitchen.commands == ["stop"]
    assert len(kitchen.requests) == 1
    assert house.state.state == MediaPlayerState.IDLE
    assert house.state.attributes["queue_size"] == 2


async def test_a_refused_track_ends_the_session(
    hass: HomeAssistant, make_house: Any, freezer: FrozenDateTimeFactory
) -> None:
    """When the speaker refuses a track, the error is shown and the queue stops."""
    house = await make_house()
    kitchen = house.speakers["media_player.kitchen"]
    kitchen.fails = HomeAssistantError("no such format")
    await house.call("select_source", source="Kitchen")
    with pytest.raises(HomeAssistantError) as raised:
        await house.play(house.album)
    assert raised.value.translation_key == "cannot_start"
    assert "Kitchen" in str(raised.value)
    assert "no such format" in str(raised.value)
    assert house.state.state == MediaPlayerState.IDLE
    await _pass(hass, freezer, timedelta(minutes=5))
    assert len(kitchen.requests) == 1


async def test_next_and_previous(
    hass: HomeAssistant, make_house: Any, freezer: FrozenDateTimeFactory
) -> None:
    """Next and previous move through the queue."""
    house = await make_house()
    kitchen = house.speakers["media_player.kitchen"]
    await house.call("select_source", source="Kitchen")
    await house.play(house.album)
    await house.call("media_next_track")
    assert house.state.attributes["queue_position"] == 2
    # At the end of the queue, next does nothing.
    await house.call("media_next_track")
    assert [request[1] for request in kitchen.requests] == [house.track_1, house.track_2]
    # Early in a track, previous goes back one.
    await house.call("media_previous_track")
    assert house.state.attributes["queue_position"] == 1
    # Well into a track, it starts the track again.
    await house.call("media_next_track")
    await _pass(hass, freezer, timedelta(seconds=20))
    await house.call("media_previous_track")
    assert house.state.attributes["queue_position"] == 2
    assert [request[1] for request in kitchen.requests] == [
        house.track_1,
        house.track_2,
        house.track_1,
        house.track_2,
        house.track_2,
    ]


async def test_adding_to_the_queue(hass: HomeAssistant, make_house: Any) -> None:
    """Add puts a track at the end, next after the current one, play starts it now."""
    house = await make_house()
    kitchen = house.speakers["media_player.kitchen"]
    await house.call("select_source", source="Kitchen")
    # Adding to an empty queue starts playing.
    await house.play(house.track_2, enqueue="add")
    assert house.state.state == MediaPlayerState.PLAYING
    assert (house.state.attributes["queue_position"], house.state.attributes["queue_size"]) == (
        1,
        1,
    )
    # Adding while something plays leaves it playing.
    await house.play(house.track_1, enqueue="add")
    assert len(kitchen.requests) == 1
    assert (house.state.attributes["queue_position"], house.state.attributes["queue_size"]) == (
        1,
        2,
    )
    await house.play(house.track_2, enqueue="next")
    assert len(kitchen.requests) == 1
    assert house.state.attributes["queue_size"] == 3
    await house.call("media_next_track")
    assert kitchen.requests[-1][1] == house.track_2
    # Play starts the new track at once and keeps the rest.
    await house.play(house.track_1, enqueue="play")
    assert kitchen.requests[-1][1] == house.track_1
    assert (house.state.attributes["queue_position"], house.state.attributes["queue_size"]) == (
        3,
        4,
    )
    await house.call("clear_playlist")
    assert house.state.attributes["queue_size"] == 0
    assert house.state.state == MediaPlayerState.IDLE
    assert kitchen.commands == ["stop"]
    with pytest.raises(ServiceValidationError) as raised:
        await house.call("media_play")
    assert raised.value.translation_key == "nothing_queued"


async def test_an_album_started_at_a_track(hass: HomeAssistant, make_house: Any) -> None:
    """The card starts an album at the track that was picked."""
    house = await make_house()
    kitchen = house.speakers["media_player.kitchen"]
    await house.call("select_source", source="Kitchen")
    await house.play(house.album, extra={"start": house.track_2})
    assert kitchen.requests == [("music", house.track_2, {"extra": {}})]
    assert (house.state.attributes["queue_position"], house.state.attributes["queue_size"]) == (
        2,
        2,
    )
    # A start that is not on the album is ignored.
    await house.play(house.album, extra={"start": house.uri("track", "nowhere")})
    assert house.state.attributes["queue_position"] == 1


async def test_repeat(hass: HomeAssistant, make_house: Any, freezer: FrozenDateTimeFactory) -> None:
    """Repeat one plays a track again, repeat all starts the queue again."""
    house = await make_house()
    kitchen = house.speakers["media_player.kitchen"]
    await house.call("select_source", source="Kitchen")
    await house.play(house.album)
    await house.call("repeat_set", repeat="one")
    assert house.state.attributes["repeat"] == "one"
    await _finish(hass, freezer, kitchen)
    assert kitchen.requests[-1][1] == house.track_1
    await house.call("repeat_set", repeat="all")
    await _finish(hass, freezer, kitchen)
    await _finish(hass, freezer, kitchen)
    assert [request[1] for request in kitchen.requests] == [
        house.track_1,
        house.track_1,
        house.track_2,
        house.track_1,
    ]
    await house.call("media_next_track")
    await house.call("media_next_track")
    assert kitchen.requests[-1][1] == house.track_1


async def test_shuffle(hass: HomeAssistant, make_house: Any) -> None:
    """Shuffle mixes what is left and keeps the current track; off puts the order back."""
    house = await make_house()
    kitchen = house.speakers["media_player.kitchen"]
    await house.call("select_source", source="Kitchen")
    await house.play(house.album)
    await house.call("media_next_track")
    assert house.state.attributes["queue_position"] == 2
    with patch("custom_components.streamline_sound.media_player._shuffle", lambda rest: None):
        await house.call("shuffle_set", shuffle=True)
    assert house.state.attributes["shuffle"] is True
    # The current track is now first, and nothing was sent to the speaker.
    assert house.state.attributes["queue_position"] == 1
    assert house.state.attributes["media_title"] == "The Ballad of El Goodo"
    assert len(kitchen.requests) == 2
    await house.call("shuffle_set", shuffle=False)
    assert house.state.attributes["queue_position"] == 2
    assert house.state.attributes["media_title"] == "The Ballad of El Goodo"

    # Started with shuffle on, an album starts at the track asked for.
    with patch("custom_components.streamline_sound.media_player._shuffle", lambda rest: None):
        await house.call("shuffle_set", shuffle=True)
        await house.play(house.album, extra={"start": house.track_2})
    assert kitchen.requests[-1][1] == house.track_2
    assert house.state.attributes["queue_position"] == 1


async def test_the_speaker_is_passed_the_controls(
    hass: HomeAssistant, make_house: Any, freezer: FrozenDateTimeFactory
) -> None:
    """Volume, mute, pause and seek go to the speaker, and what it can do shows."""
    plain = Speaker("Office", MediaPlayerEntityFeature.PLAY_MEDIA)
    house = await make_house(speakers=[Speaker("Kitchen"), plain])
    kitchen = house.speakers["media_player.kitchen"]
    await house.call("select_source", source="Office")
    features = MediaPlayerEntityFeature(house.state.attributes["supported_features"])
    assert not features & MediaPlayerEntityFeature.VOLUME_SET
    assert not features & MediaPlayerEntityFeature.PAUSE
    assert features & MediaPlayerEntityFeature.NEXT_TRACK

    await house.call("select_source", source="Kitchen")
    features = MediaPlayerEntityFeature(house.state.attributes["supported_features"])
    for feature in (
        MediaPlayerEntityFeature.VOLUME_SET,
        MediaPlayerEntityFeature.VOLUME_MUTE,
        MediaPlayerEntityFeature.PAUSE,
        MediaPlayerEntityFeature.SEEK,
    ):
        assert features & feature
    await house.call("volume_set", volume_level=0.7)
    assert house.state.attributes["volume_level"] == 0.7
    await house.call("volume_mute", is_volume_muted=True)
    assert house.state.attributes["is_volume_muted"] is True
    await house.play(house.album)
    await house.call("media_pause")
    await house.call("media_play")
    assert house.state.state == MediaPlayerState.PLAYING
    assert kitchen.commands == [("volume", 0.7), ("mute", True), "pause", "play"]

    # A jump to near the end counts: the track then ends, and the next follows.
    await house.call("media_seek", seek_position=190)
    assert kitchen.commands[-1] == ("seek", 190)
    assert house.state.attributes["media_position"] == 190
    await _pass(hass, freezer, timedelta(seconds=11))
    kitchen.report(MediaPlayerState.IDLE)
    await hass.async_block_till_done()
    assert kitchen.requests[-1][1] == house.track_2


async def test_choosing_another_speaker_moves_the_music(
    hass: HomeAssistant, make_house: Any, freezer: FrozenDateTimeFactory
) -> None:
    """What is playing stops on the old speaker and starts on the new one."""
    house = await make_house()
    kitchen = house.speakers["media_player.kitchen"]
    office = house.speakers["media_player.office"]
    await house.call("select_source", source="Kitchen")
    await house.play(house.album)
    await house.call("media_next_track")
    await house.call("select_source", source="Office")
    assert kitchen.commands == ["stop"]
    assert [request[1] for request in office.requests] == [house.track_2]
    assert house.state.state == MediaPlayerState.PLAYING
    assert house.state.attributes["queue_position"] == 2
    # The old speaker is no longer followed.
    await _pass(hass, freezer, WHOLE_TRACK)
    kitchen.report(MediaPlayerState.PLAYING)
    kitchen.report(MediaPlayerState.IDLE)
    await hass.async_block_till_done()
    assert len(office.requests) == 1
    assert house.state.state == MediaPlayerState.PLAYING


async def test_the_position_is_the_speakers_when_it_reports_one(
    hass: HomeAssistant, make_house: Any, freezer: FrozenDateTimeFactory
) -> None:
    """The position shown is the speaker's own, or else our count of what played."""
    house = await make_house()
    kitchen = house.speakers["media_player.kitchen"]
    await house.call("select_source", source="Kitchen")
    await house.play(house.album)
    assert house.state.attributes["media_position"] == 0
    await _pass(hass, freezer, timedelta(seconds=30))
    await house.call("media_pause")
    assert house.state.attributes["media_position"] == 30
    at = house.state.attributes["media_position_updated_at"]
    kitchen.report(MediaPlayerState.PAUSED, media_position=42, media_position_updated_at=at)
    await hass.async_block_till_done()
    assert house.state.attributes["media_position"] == 42


# SOUND is asked only when somebody plays or opens something.


async def test_nothing_is_read_from_sound_while_music_plays(
    hass: HomeAssistant, make_house: Any, sound: SoundServer, freezer: FrozenDateTimeFactory
) -> None:
    """A playing queue asks SOUND for nothing until the next track is due."""
    house = await make_house()
    kitchen = house.speakers["media_player.kitchen"]
    await house.call("select_source", source="Kitchen")
    await house.play(house.album)
    before = _library_calls(sound)
    for _ in range(18):
        await _pass(hass, freezer, timedelta(seconds=10))
        kitchen.report(MediaPlayerState.PLAYING, volume_level=0.5)
        await hass.async_block_till_done()
    assert _library_calls(sound) == before


async def test_setting_up_asks_sound_nothing_for_the_player(
    hass: HomeAssistant, make_house: Any, sound: SoundServer
) -> None:
    """The player and its speaker list cost SOUND nothing."""
    house = await make_house()
    await house.call("select_source", source="Kitchen")
    await house.call("volume_set", volume_level=0.2)
    assert _library_calls(sound) == []


# Without a key, and with a refused one.


async def test_without_a_key_it_says_a_key_is_needed(
    hass: HomeAssistant, make_house: Any, sound: SoundServer, hass_ws_client: WebSocketGenerator
) -> None:
    """With no key, browsing and playing say so, and SOUND is not asked."""
    house = await make_house(SCOPE_NONE)
    before = len(sound.calls())
    client = await hass_ws_client(hass)
    await client.send_json_auto_id({"type": "media_player/browse_media", "entity_id": house.player})
    answer = await client.receive_json()
    assert answer["success"] is False
    assert "needs a key" in answer["error"]["message"]
    await house.call("select_source", source="Kitchen")
    with pytest.raises(ServiceValidationError) as raised:
        await house.play(house.album)
    assert raised.value.translation_key == "no_key"
    assert len(sound.calls()) == before
    assert not house.speakers["media_player.kitchen"].requests


async def test_a_refused_key_starts_reauthentication(
    hass: HomeAssistant, make_house: Any, sound: SoundServer
) -> None:
    """When SOUND refuses the key for an album, the user is asked for a new one."""
    house = await make_house()
    await house.call("select_source", source="Kitchen")
    sound.limited_keys.clear()
    with pytest.raises(HomeAssistantError) as raised:
        await house.play(house.album)
    assert raised.value.translation_key == "key_refused"
    flows = hass.config_entries.flow.async_progress()
    assert [flow["context"]["source"] for flow in flows] == [SOURCE_REAUTH]
    assert not house.speakers["media_player.kitchen"].requests


async def test_a_refused_key_while_browsing_starts_reauthentication(
    hass: HomeAssistant, make_house: Any, sound: SoundServer
) -> None:
    """The same when the key is refused for a place somebody opens."""
    house = await make_house()
    sound.limited_keys.clear()
    player = hass.data["media_player"].get_entity(house.player)
    with pytest.raises(BrowseError) as raised:
        await player.async_browse_media("music", house.album)
    assert raised.value.translation_key == "key_refused"
    flows = hass.config_entries.flow.async_progress()
    assert [flow["context"]["source"] for flow in flows] == [SOURCE_REAUTH]


async def test_only_the_library_is_played(hass: HomeAssistant, make_house: Any) -> None:
    """Anything that is not a place in the SOUND library is refused."""
    house = await make_house()
    kitchen = house.speakers["media_player.kitchen"]
    await house.call("select_source", source="Kitchen")
    for address in ("https://example.com/a.mp3", "media-source://radio_browser/x"):
        with pytest.raises(ServiceValidationError) as raised:
            await house.play(address)
        assert raised.value.translation_key == "not_in_library"
    with pytest.raises(ServiceValidationError) as raised:
        await house.play(house.uri("artists", "1"))
    assert raised.value.translation_key == "place_not_playable"
    assert not kitchen.requests


# Browsing through the player.


async def test_browsing_through_the_player(
    hass: HomeAssistant, make_house: Any, sound: SoundServer, hass_ws_client: WebSocketGenerator
) -> None:
    """The card browses through the player: same places, albums playable whole."""
    house = await make_house()
    client = await hass_ws_client(hass)

    async def browse(address: str | None = None) -> dict[str, Any]:
        message: dict[str, Any] = {"type": "media_player/browse_media", "entity_id": house.player}
        if address is not None:
            message |= {"media_content_id": address, "media_content_type": "music"}
        await client.send_json_auto_id(message)
        answer = await client.receive_json()
        assert answer["success"], answer
        return answer["result"]

    # The top level is not asked of SOUND.
    before = len(sound.calls())
    menu = await browse()
    assert [child["title"] for child in menu["children"]] == ["Artists", "Albums", "Recently added"]
    assert len(sound.calls()) == before

    albums = await browse(menu["children"][1]["media_content_id"])
    album = albums["children"][1]
    assert album["title"] == "#1 Record (Big Star)"
    assert album["media_content_id"] == house.album
    assert album["can_play"] is True
    assert album["can_expand"] is True

    tracks = await browse(house.album)
    assert tracks["can_play"] is True
    assert [child["title"] for child in tracks["children"]] == [
        "1. Feel",
        "2. The Ballad of El Goodo",
    ]
    assert tracks["children"][0]["media_content_id"] == house.track_1
    assert _library_calls(sound) == ["/api/library/albums", ALBUM_TRACKS]

    # The same place through the media source: a speaker cannot play an album.
    plain = await media_source.async_browse_media(hass, house.album)
    assert plain.can_play is False


async def test_covers_come_through_home_assistant(
    hass: HomeAssistant,
    make_house: Any,
    sound: SoundServer,
    hass_ws_client: WebSocketGenerator,
    hass_client: ClientSessionGenerator,
) -> None:
    """A browser loads covers from Home Assistant, which fetches them without the key."""
    house = await make_house()
    client = await hass_ws_client(hass)
    await client.send_json_auto_id(
        {
            "type": "media_player/browse_media",
            "entity_id": house.player,
            "media_content_id": house.album,
            "media_content_type": "music",
        }
    )
    answer = await client.receive_json()
    cover = answer["result"]["children"][0]["thumbnail"]
    assert cover.startswith(f"/api/media_player_proxy/{house.player}/browse_media/")
    assert BASE_URL not in repr(answer["result"])

    http = await hass_client()
    response = await http.get(cover)
    assert response.status == 200
    assert await response.read() == COVER_BYTES
    fetched = sound.calls(f"/api/sound/artwork/{COVER_HASH}")
    assert len(fetched) == 1
    assert "x-api-key" not in fetched[0][1]

    # Only a cover is fetched: not an address, and not another path.
    player = hass.data["media_player"].get_entity(house.player)
    before = len(sound.calls())
    for image in ("http://elsewhere.test/a.jpg", "../../health", "a/b", ""):
        assert await player.async_get_browse_image("music", "cover", image) == (None, None)
    assert await player.async_get_browse_image("music", "other", COVER_HASH) == (None, None)
    assert len(sound.calls()) == before

    # The cover of what is playing is fetched by Home Assistant too.
    await house.call("select_source", source="Kitchen")
    await house.play(house.album)
    assert house.state.attributes["entity_picture"].startswith(
        f"/api/media_player_proxy/{house.player}?"
    )
