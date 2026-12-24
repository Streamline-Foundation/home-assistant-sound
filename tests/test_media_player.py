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
        self.ends_as = MediaPlayerState.IDLE
        self.breaks: Exception | None = None
        self._over: asyncio.Event | None = None
        self._calls: list[asyncio.Event] = []

    async def async_play_media(self, media_type: str, media_id: str, **kwargs: Any) -> None:
        """Resolve a media source address the way a real speaker integration does."""
        self.requests.append((media_type, media_id, kwargs))
        if self.fails is not None:
            raise self.fails
        if self._over is not None and not self._over.is_set():
            # One track at a time, as with the real thing.
            raise HomeAssistantError("already playing a track")
        if media_source.is_media_source_id(media_id):
            item = await media_source.async_resolve_media(self.hass, media_id, self.entity_id)
            media_id = item.url
        self.addresses.append(media_id)
        if self.plays:
            self.report(MediaPlayerState.PLAYING, media_content_id=media_id)
        if self.inside_call:
            self._over = over = asyncio.Event()
            self._calls.append(over)
            await over.wait()
            if self.breaks is not None:
                raise self.breaks
            if self.plays:
                self.report(self.ends_as)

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
        """Stop."""
        self.commands.append("stop")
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


class House:
    """A Home Assistant with speakers and one SOUND server."""

    def __init__(
        self, hass: HomeAssistant, entry: MockConfigEntry, speakers: list[Speaker]
    ) -> None:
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

    made: list[Speaker] = []

    async def _make(
        scope: str = SCOPE_LIMITED, speakers: list[Speaker] | None = None, **entry: Any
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
    # The next one is sent, and again taken to be playing after a while.
    await _pass(hass, freezer, timedelta(seconds=11), patient=False)
    assert [request[1] for request in kitchen.requests] == [house.track_1, house.track_2]
    assert house.state.attributes["queue_position"] == 2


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
