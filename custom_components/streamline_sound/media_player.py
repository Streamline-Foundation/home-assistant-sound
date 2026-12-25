"""A player for the library of a SOUND server.

SOUND streams music; it does not play it. This entity is the player: it
keeps a queue in Home Assistant and has one of the house's speakers play it,
one track at a time. The speakers are its sources.

Four rules shape it:

- The speaker is handed the track's `media-source://` address, exactly as
  the media browser hands it over. The speaker's own integration then asks
  the media source for an address, and gets one that carries SOUND's stream
  token. The configured key never leaves Home Assistant, and the check that
  keeps it in is in one place (`SoundClient.select_stream`).
- SOUND is asked only when a person plays something: once for the tracks of
  an album or an artist. Nothing here reads SOUND on a timer.
- The next track is started only when the speaker has reported playing the
  current one for about its whole length. A track that never starts, or one
  that is stopped on the speaker itself, ends the session instead. So a
  speaker that cannot play the stream is never fed the rest of the queue.
- The queue is kept in memory. A restart of Home Assistant forgets it; the
  chosen speaker is remembered.

Speakers take a track in one of two ways, and both are handled. Most accept
it and report what they play from then on. Some play it inside the call
itself: Home Assistant's Apple TV integration streams the file to the
device over AirPlay and returns when the track is over. For those the end
of the call is the end of the track.

Commands may come while an earlier one is still waiting on a speaker. They
are taken one at a time, and the last one wins: an earlier command that
finds a later one has come gives way before it sends anything.

Speakers differ in how they stop, too, and nothing here may assume the kind:

- A play call that is still running when the speaker is to stop, or to be
  given another track, is waited for a moment and then cancelled. A speaker
  that is still opening a track does not hear a stop.
- A speaker with no Stop is paused instead, and its pause may be a key that
  toggles. It is pressed only on a speaker seen playing, and not again
  until the speaker has reported something else in between.
- When a track may still be on its way after the speaker was told to stop,
  the speaker is watched for a short while and stopped when it starts.
- A "playing" report counts for a track only when it cannot be the track
  before: the speaker was not playing when the track was sent, or has
  stopped since.
- Guesses about a speaker never end a session. They may send the next track,
  when the track counts as played; ending is left to the plain rules.
"""

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial
import logging
import random
import re
from typing import Any, override
from urllib.parse import urlsplit

from homeassistant.components.media_player import (
    ATTR_MEDIA_CONTENT_ID,
    ATTR_MEDIA_CONTENT_TYPE,
    ATTR_MEDIA_DURATION,
    ATTR_MEDIA_ENQUEUE,
    ATTR_MEDIA_EXTRA,
    ATTR_MEDIA_POSITION,
    ATTR_MEDIA_POSITION_UPDATED_AT,
    ATTR_MEDIA_SEEK_POSITION,
    ATTR_MEDIA_VOLUME_LEVEL,
    ATTR_MEDIA_VOLUME_MUTED,
    DOMAIN as MEDIA_PLAYER_DOMAIN,
    SERVICE_PLAY_MEDIA,
    BrowseError,
    BrowseMedia,
    MediaPlayerDeviceClass,
    MediaPlayerEnqueue,
    MediaPlayerEntity,
    MediaPlayerEntityDescription,
    MediaPlayerEntityFeature,
    MediaPlayerState,
    MediaType,
    RepeatMode,
)
from homeassistant.config_entries import SIGNAL_CONFIG_ENTRY_CHANGED, ConfigEntryChange
from homeassistant.const import (
    ATTR_ENTITY_ID,
    ATTR_SUPPORTED_FEATURES,
    EVENT_HOMEASSISTANT_STARTED,
    SERVICE_MEDIA_PAUSE,
    SERVICE_MEDIA_PLAY,
    SERVICE_MEDIA_SEEK,
    SERVICE_MEDIA_STOP,
    SERVICE_VOLUME_DOWN,
    SERVICE_VOLUME_MUTE,
    SERVICE_VOLUME_SET,
    SERVICE_VOLUME_UP,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import (
    CALLBACK_TYPE,
    Event,
    EventStateChangedData,
    HomeAssistant,
    State,
    callback,
)
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_component import async_update_entity
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.event import (
    async_call_later,
    async_track_state_added_domain,
    async_track_state_change_event,
    async_track_state_removed_domain,
)
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.util import dt as dt_util

from .api import SoundAuthError, SoundError
from .const import CONF_SPEAKERS, DOMAIN, SCOPE_NONE
from .coordinator import SoundConfigEntry, SoundCoordinator
from .entity import SoundEntity
from .library import Track, address_of, split_media_id

_LOGGER = logging.getLogger(__name__)

# The coordinator does the reading, and the commands go to another entity.
PARALLEL_UPDATES = 0

# After a track is sent, a speaker may report "idle" for a moment before it
# plays. That long, an idle speaker is not taken to have stopped.
SETTLE_TIME = timedelta(seconds=10)
# A speaker that is not playing this long after it accepted a track is taken
# not to have started it.
START_TIMEOUT = timedelta(seconds=30)
# A speaker whose play call has not returned after this long, and that has
# not reported playing either, is taken to be playing inside the call.
SEND_WAIT = timedelta(seconds=10)
# How long a speaker gets to end a play call that is to end, and to take a
# stop, before the call is cancelled and the player goes on.
STOP_WAIT = timedelta(seconds=5)
# How long a speaker is watched after a stop that may have come before the
# track did. Longer than a polled speaker goes between two reports.
WATCH_TIME = timedelta(seconds=15)
# A track counts as played to its end when the speaker reported playing for
# its length, less this much: speakers report "playing" a little late.
END_TOLERANCE = 15.0
# A track of unknown length counts as played to its end after this long.
UNKNOWN_LENGTH_PLAYED = 30.0
# "Previous" goes back a track only this early in a track; later it starts
# the track again.
RESTART_AFTER = 5.0

ATTR_QUEUE_POSITION = "queue_position"
ATTR_QUEUE_SIZE = "queue_size"
ATTR_SPEAKER = "speaker"
# Whether a pause on the chosen speaker stops the track instead.
ATTR_PAUSE_STOPS = "pause_stops"
# An option of `play_media`: the track of an album or a list to start with.
EXTRA_START = "start"

_ACTIVE = (MediaPlayerState.PLAYING, MediaPlayerState.PAUSED, MediaPlayerState.BUFFERING)
_AWAY = (STATE_UNAVAILABLE, STATE_UNKNOWN)

_ALWAYS = (
    MediaPlayerEntityFeature.PLAY
    | MediaPlayerEntityFeature.STOP
    | MediaPlayerEntityFeature.NEXT_TRACK
    | MediaPlayerEntityFeature.PREVIOUS_TRACK
    | MediaPlayerEntityFeature.PLAY_MEDIA
    | MediaPlayerEntityFeature.MEDIA_ENQUEUE
    | MediaPlayerEntityFeature.BROWSE_MEDIA
    | MediaPlayerEntityFeature.CLEAR_PLAYLIST
    | MediaPlayerEntityFeature.SELECT_SOURCE
    | MediaPlayerEntityFeature.SHUFFLE_SET
    | MediaPlayerEntityFeature.REPEAT_SET
)
# Offered when the chosen speaker can do them.
_FROM_SPEAKER = (
    MediaPlayerEntityFeature.PAUSE
    | MediaPlayerEntityFeature.SEEK
    | MediaPlayerEntityFeature.VOLUME_SET
    | MediaPlayerEntityFeature.VOLUME_STEP
    | MediaPlayerEntityFeature.VOLUME_MUTE
)

_shuffle = random.SystemRandom().shuffle

# A cover is named by its hash. Nothing else is fetched for a browser.
_COVER_HASH = re.compile(r"[A-Za-z0-9._-]{1,128}")
# What the address of a cover fetched through Home Assistant is filed under.
_COVER = "cover"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SoundConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the player of a SOUND server."""
    async_add_entities([SoundPlayer(entry.runtime_data)])


@dataclass(slots=True)
class _Session:
    """One track on its way to a speaker, or playing on it."""

    track: Track
    speaker: str
    # When the speaker took the track: its call returned, it reported
    # playing, or it was given long enough. None while it is being sent.
    sent_at: datetime | None = None
    # How long the speaker has reported playing, and since when it does now.
    played: float = 0.0
    playing_since: datetime | None = None
    # Whether the speaker has named an address on this SOUND server.
    ours_seen: bool = False
    # The length the speaker reports, for a track SOUND gave no length for.
    reported_duration: float | None = None
    # The play call, and whether it is running: from just before it is made
    # until the speaker returns from it.
    call: asyncio.Task[None] | None = None
    calling: bool = False
    # Resolved once the speaker has taken the track, or the call has failed.
    taken: asyncio.Future[None] | None = None
    # Ends the wait for the speaker to take the track.
    unsub_wait: CALLBACK_TYPE | None = None
    # Whether the speaker was playing when the track was sent and has not
    # stopped since: what it reports as playing may be the track before.
    busy_before: bool = False
    # Whether the speaker has reported playing this track, and whether it
    # did so while its call was still running.
    heard: bool = False
    played_in_call: bool = False
    # How long a call ran after the track was taken, for a speaker that
    # reported nothing during it and has reported nothing since.
    silent_call: float = 0.0

    @property
    def inside_call(self) -> bool:
        """Whether the speaker has taken the track and is still inside its play call."""
        return self.sent_at is not None and self.calling

    def stop_clock(self, now: datetime) -> None:
        """Stop counting played time."""
        if self.playing_since is not None:
            self.played += max(0.0, (now - self.playing_since).total_seconds())
            self.playing_since = None

    def position(self, now: datetime) -> float:
        """Return how far into the track the speaker is, by our own count."""
        if self.playing_since is None:
            return self.played
        return self.played + max(0.0, (now - self.playing_since).total_seconds())


def _features(hass: HomeAssistant, registry: er.EntityRegistry, entity_id: str) -> int:
    """Return what a media player can do, also while it is unavailable."""
    state = hass.states.get(entity_id)
    if state is not None and (found := state.attributes.get(ATTR_SUPPORTED_FEATURES)) is not None:
        return int(found)
    entry = registry.async_get(entity_id)
    return entry.supported_features if entry is not None else 0


def _number(value: Any) -> float | None:
    """Return a non-negative number, or None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if value >= 0 else None


class SoundPlayer(SoundEntity, MediaPlayerEntity, RestoreEntity):
    """Play the library of a SOUND server on a speaker of the house."""

    _attr_name = None
    _attr_device_class = MediaPlayerDeviceClass.SPEAKER
    _attr_media_content_type = MediaType.MUSIC
    # Covers are on the SOUND server, which a browser away from home cannot
    # reach. Home Assistant fetches them for it.
    _attr_media_image_remotely_accessible = False
    # The player has something to say, and can stop a speaker, while SOUND
    # is down.
    _needs_server = False

    def __init__(self, coordinator: SoundCoordinator) -> None:
        """Initialize the player."""
        super().__init__(coordinator, MediaPlayerEntityDescription(key="player"))
        self._entry = coordinator.config_entry
        self._library = coordinator.library
        # What a speaker's address of a track on this server contains.
        self._server = urlsplit(coordinator.client.base_url).netloc
        self._speaker: str | None = None
        self._queue: list[Track] = []
        # The queue in the order it was put together, for when shuffle goes off.
        self._unshuffled: list[Track] = []
        self._index: int | None = None
        self._session: _Session | None = None
        self._shuffle = False
        self._repeat = RepeatMode.OFF
        self._names: dict[str, str] = {}
        self._unsub_speaker: CALLBACK_TYPE | None = None
        self._unsub_timer: CALLBACK_TYPE | None = None
        # Counts the commands that decide what a speaker is to do. A command
        # that finds the count moved on has been overtaken.
        self._command = 0
        # Counts only the commands somebody gave: not the tracks the player
        # goes on to by itself. A command that has to ask SOUND first gives
        # way to one given meanwhile, and not to the queue moving on.
        self._asked = 0
        # Lets one command at a time free a speaker and send it a track.
        self._gate = asyncio.Lock()
        # The track whose play call is still running on each speaker,
        # whether or not that track is still the one being followed.
        self._calls: dict[str, _Session] = {}
        # Speakers seen to play a track inside the play call.
        self._inside: set[str] = set()
        # The track that was last sent, while its speaker has not been told
        # to stop since. Stop reaches that speaker also when no track is
        # being followed, and knows whether the track was heard playing.
        self._last_sent: _Session | None = None
        # Speakers watched after a stop that may have come before the track.
        self._watches: dict[str, tuple[CALLBACK_TYPE, CALLBACK_TYPE]] = {}
        # Whether what was playing is on its way to another speaker.
        self._moving = False
        # Set when the player is removed: nothing is started after that.
        self._removed = False

    # Life cycle.

    @override
    async def async_added_to_hass(self) -> None:
        """Remember the speaker of the last run, and follow the speakers."""
        await super().async_added_to_hass()
        last = await self.async_get_last_state()
        if last is not None and isinstance(found := last.attributes.get(ATTR_SPEAKER), str):
            self._speaker = found
        self._follow_speaker()

        @callback
        def _speakers_changed(_event: Event[Any] | None = None) -> None:
            self.async_write_ha_state()

        self.async_on_remove(
            async_track_state_added_domain(self.hass, MEDIA_PLAYER_DOMAIN, _speakers_changed)
        )
        self.async_on_remove(
            async_track_state_removed_domain(self.hass, MEDIA_PLAYER_DOMAIN, _speakers_changed)
        )
        self.async_on_remove(
            self.hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, _speakers_changed)
        )

        @callback
        def _entry_changed(_change: ConfigEntryChange, entry: SoundConfigEntry) -> None:
            # The speakers on offer are an option. Not an update listener:
            # Home Assistant takes one of those for a wish to do the reload
            # after a reconfigure ourselves, and says so in the log.
            if entry.entry_id == self._entry.entry_id:
                self.async_write_ha_state()

        self.async_on_remove(
            async_dispatcher_connect(self.hass, SIGNAL_CONFIG_ENTRY_CHANGED, _entry_changed)
        )

    @override
    async def async_will_remove_from_hass(self) -> None:
        """Stop following the speaker.

        What an ordinary speaker plays is left alone. A play call that is
        still running belongs to the config entry and ends with it, which
        stops a speaker that plays inside its call.
        """
        await super().async_will_remove_from_hass()
        # A command that is still waiting must not go on from a player that
        # is gone: it would send tracks nobody can stop. Counting a command
        # calls off what waits; the mark refuses what comes after.
        self._removed = True
        self._new_command()
        self._end_session()
        for speaker in list(self._watches):
            self._unwatch(speaker)
        if self._unsub_speaker is not None:
            self._unsub_speaker()
            self._unsub_speaker = None

    # The speakers.

    def _speakers(self) -> dict[str, str]:
        """Return the speakers on offer: the name of each, and its entity id.

        Every media player that can be told to play something, except the
        players of this integration. The option narrows that to a chosen few.
        """
        registry = er.async_get(self.hass)
        chosen = self._entry.options.get(CONF_SPEAKERS) or None
        found: list[tuple[str, str]] = []
        for state in self.hass.states.async_all(MEDIA_PLAYER_DOMAIN):
            entity_id = state.entity_id
            if chosen is not None and entity_id not in chosen:
                continue
            entry = registry.async_get(entity_id)
            if entry is not None and entry.platform == DOMAIN:
                continue
            if not _features(self.hass, registry, entity_id) & MediaPlayerEntityFeature.PLAY_MEDIA:
                continue
            found.append((state.name, entity_id))
        found.sort(key=lambda item: (item[0].casefold(), item[1]))
        names = [name for name, _entity_id in found]
        return {
            (name if names.count(name) == 1 else f"{name} ({entity_id})"): entity_id
            for name, entity_id in found
        }

    def _chosen(self) -> str | None:
        """Return the chosen speaker, as long as it is on offer.

        A speaker that was chosen and has since been left out under
        Configure, or is gone, is remembered but not played on.
        """
        if self._speaker and self._speaker in self._speakers().values():
            return self._speaker
        return None

    def _speaker_state(self) -> State | None:
        """Return the state of the chosen speaker."""
        chosen = self._chosen()
        return self.hass.states.get(chosen) if chosen else None

    def _speaker_features(self) -> int:
        """Return what the chosen speaker can do."""
        chosen = self._chosen()
        if not chosen:
            return 0
        return _features(self.hass, er.async_get(self.hass), chosen)

    def _follow_speaker(self) -> None:
        """Listen to the chosen speaker, and to no other."""
        if self._unsub_speaker is not None:
            self._unsub_speaker()
            self._unsub_speaker = None
        if self._speaker:
            self._unsub_speaker = async_track_state_change_event(
                self.hass, [self._speaker], self._speaker_changed
            )

    @callback
    def _speaker_changed(self, event: Event[EventStateChangedData]) -> None:
        """Take in a new state of the chosen speaker."""
        session = self._session
        if (
            session is not None
            and event.data["entity_id"] == session.speaker
            # A track that still waits to be sent has nothing to do with
            # what the speaker reports: that is of the track before.
            and session.taken is not None
        ):
            self._follow(session, event.data["new_state"])
        self.async_write_ha_state()

    def _follow(self, session: _Session, state: State | None) -> None:
        """Work out what a new state of the speaker means for the track."""
        now = dt_util.utcnow()
        value = state.state if state is not None else STATE_UNAVAILABLE
        if state is not None and value in _ACTIVE:
            if self._taken_over(session, state):
                # Something else is playing there now. Let it be, and do not
                # stop it later either.
                self._last_sent = None
                self._end_session()
                return
            if (length := _number(state.attributes.get(ATTR_MEDIA_DURATION))) is not None:
                session.reported_duration = length or None
        if value == MediaPlayerState.PLAYING:
            if session.playing_since is None:
                session.playing_since = now
            if session.busy_before:
                # It was playing when the track was sent and has not
                # stopped since: this may still be the track before.
                return
            session.heard = True
            if session.calling:
                session.played_in_call = True
            self._mark_taken(session, now)
            return
        session.busy_before = False
        session.stop_clock(now)
        if value in _ACTIVE or value in _AWAY:
            # Paused, loading, or out of reach: wait.
            return
        if session.inside_call:
            # Still inside its play call. The end of the call says when the
            # track is over, whatever the speaker reports meanwhile.
            return
        if session.sent_at is None or now - session.sent_at < SETTLE_TIME:
            # Speakers pass through "idle" on the way to a new track. The
            # timer set when the track was taken looks again.
            return
        self._track_stopped(session, now)

    def _taken_over(self, session: _Session, state: State) -> bool:
        """Whether the speaker is now playing something that is not ours.

        A speaker that names what it plays names an address on this SOUND
        server for one of our tracks. Once it has, any other address means
        somebody started something else there. A speaker that never names an
        address of ours cannot be told apart, and is trusted.
        """
        content = state.attributes.get(ATTR_MEDIA_CONTENT_ID)
        if not isinstance(content, str) or not content:
            return False
        if self._server in content:
            session.ours_seen = True
            return False
        return session.ours_seen

    def _finished(self, session: _Session, played: float | None = None) -> bool:
        """Whether the track was played to its end, by the speaker's own reports.

        Only time the speaker reported playing counts, so a track that never
        started has not ended.
        """
        if played is None:
            played = session.played
        length = session.track.duration or session.reported_duration
        if length is None:
            return played >= UNKNOWN_LENGTH_PLAYED
        # At least half of it, so a track shorter than the tolerance does
        # not count as played when nothing of it was.
        return played >= max(length - END_TOLERANCE, length / 2)

    def _track_stopped(self, session: _Session, now: datetime) -> None:
        """The speaker has nothing playing any more: go on, or end the session."""
        session.stop_clock(now)
        if not self._finished(session):
            # Stopped on the speaker itself, or never started.
            self._end_session()
            return
        following = self._following()
        if following is None:
            # The queue is through. Play starts it again from the top.
            self._end_session()
            self._index = 0
            self._last_sent = None
            return
        self.hass.async_create_task(self._async_go_on(session, following), eager_start=True)

    async def _async_go_on(self, finished: _Session, index: int) -> None:
        """Start the next track by ourselves. Nobody is there to show an error to."""
        try:
            await self._async_start(index, own=True)
        except Exception as err:  # whatever a speaker's integration raises
            _LOGGER.warning("The queue stopped: %s", err)
            if self._session is finished:
                # The start was refused before it began: the track that
                # ended must not stay as if it were still on its way.
                self._end_session()
                self.async_write_ha_state()

    def _following(self) -> int | None:
        """Return the place in the queue that comes after the current one."""
        if self._index is None:
            return None
        if self._repeat == RepeatMode.ONE:
            return self._index
        if self._index + 1 < len(self._queue):
            return self._index + 1
        if self._repeat == RepeatMode.ALL and self._queue:
            return 0
        return None

    def _end_session(self) -> None:
        """Stop following a track. The queue and the place in it are kept."""
        self._cancel_timer()
        self._session = None

    def _cancel_timer(self) -> None:
        if self._unsub_timer is not None:
            self._unsub_timer()
            self._unsub_timer = None

    def _check_later(self, after: timedelta) -> None:
        """Look at the speaker again after a while."""
        self._cancel_timer()
        self._unsub_timer = async_call_later(self.hass, after, self._async_check_started)

    async def _async_check_started(self, _now: datetime) -> None:
        """Some time after a track was taken, see that the speaker took it up."""
        self._unsub_timer = None
        session = self._session
        if session is None or session.sent_at is None:
            return
        if session.calling:
            # Still inside its play call: it is playing. The call's end says
            # when it is over. A speaker that showed "playing" when the
            # track was sent and has shown nothing else since had its
            # reports left out, as possibly of the music before. This long
            # into the call they are of this track, played inside the call.
            state = self.hass.states.get(session.speaker)
            if state is not None and state.state == MediaPlayerState.PLAYING:
                session.busy_before = False
                session.heard = True
                session.played_in_call = True
            return
        state = self.hass.states.get(session.speaker)
        if state is None or state.state not in _ACTIVE:
            # A speaker that is asked now and then may not have been asked
            # since the track was sent.
            await async_update_entity(self.hass, session.speaker)
            if self._session is not session:
                return
            state = self.hass.states.get(session.speaker)
        if state is not None and (state.state in _ACTIVE or state.state in _AWAY):
            if state.state == MediaPlayerState.PLAYING:
                # Playing this long after the track was sent: it is ours.
                session.busy_before = False
                session.heard = True
            return
        if session.silent_call:
            # It said nothing during a long call and has said nothing since:
            # it played inside that call without a word.
            session.played = max(session.played, session.silent_call)
            if self._finished(session):
                self._inside.add(session.speaker)
        self._track_stopped(session, dt_util.utcnow())
        self.async_write_ha_state()

    # Sending.

    async def _async_tell(self, speaker: str, service: str, **data: Any) -> None:
        """Pass a command on to a speaker."""
        await self.hass.services.async_call(
            MEDIA_PLAYER_DOMAIN,
            service,
            {ATTR_ENTITY_ID: speaker, **data},
            blocking=True,
            context=self._context,
        )

    async def _async_wait(self, waited: asyncio.Future[Any], limit: timedelta) -> None:
        """Wait for something, but no longer than `limit` by Home Assistant's clock."""
        if waited.done():
            return
        over: asyncio.Future[None] = self.hass.loop.create_future()

        @callback
        def _settle(*_: Any) -> None:
            if not over.done():
                over.set_result(None)

        waited.add_done_callback(_settle)
        unsub = async_call_later(self.hass, limit, _settle)
        try:
            await over
        finally:
            unsub()
            waited.remove_done_callback(_settle)

    def _new_command(self, *, own: bool = False) -> int:
        """Count a command that decides what a speaker is to do, and return its number.

        `own` is for the player going on to the next track by itself.
        """
        self._command += 1
        if not own:
            self._asked += 1
        self._moving = False
        return self._command

    async def _async_quiet(self, speaker: str) -> bool:
        """Tell a speaker to stop, by the gentlest way it has. Return whether it was told.

        A speaker with no Stop is paused, and its pause may be a key that
        toggles: it is pressed only when the speaker shows as playing. The
        command gets a time limit, and is taken back when it has not gone
        through by then: a speaker that takes one command at a time would
        otherwise carry it out later, on who knows what.
        """
        features = _features(self.hass, er.async_get(self.hass), speaker)
        if features & MediaPlayerEntityFeature.STOP:
            service = SERVICE_MEDIA_STOP
        elif features & MediaPlayerEntityFeature.PAUSE:
            state = self.hass.states.get(speaker)
            if state is None or state.state != MediaPlayerState.PLAYING:
                return False
            service = SERVICE_MEDIA_PAUSE
        else:
            return False
        telling = self._entry.async_create_background_task(
            self.hass,
            self._async_tell(speaker, service),
            name=f"{DOMAIN} stop {speaker}",
            eager_start=True,
        )
        await self._async_wait(telling, STOP_WAIT)
        if not telling.done():
            telling.cancel()
            return False
        if telling.cancelled():
            return False
        if (err := telling.exception()) is not None:
            # The speaker's own failure must not stop the queue.
            _LOGGER.warning("Could not stop %s: %s", self._name_of(speaker), err)
            return False
        return True

    async def _async_release(self, speaker: str, *, stop: bool) -> None:
        """Take a speaker off the track it has from us.

        `stop` says whether it is to fall silent, or is about to be sent
        another track. See the top of this file for what may and may not
        be assumed.
        """
        held = self._calls.get(speaker)
        call = held.call if held is not None else None
        running = call is not None and not call.done()
        stops = bool(
            _features(self.hass, er.async_get(self.hass), speaker) & MediaPlayerEntityFeature.STOP
        )
        told = cancelled = False
        if call is not None and running:
            if stops:
                # A stop is safe to say twice. A pause is not, and what its
                # key would do while a track is being opened cannot be known.
                told = await self._async_quiet(speaker)
            await self._async_wait(call, STOP_WAIT)
            if not call.done():
                call.cancel()
                cancelled = True
                await self._async_wait(call, STOP_WAIT)
        if not stop:
            return
        # The track it has is the one last sent: a speaker is only ever
        # stopped as the one that got it, or for a call still running after
        # the player let go, of which nothing more is known.
        track = self._last_sent
        # Whether the track may only start after the speaker was told: it
        # was not heard playing yet, or its call would not end.
        on_its_way = cancelled or (track is not None and not track.heard)
        if on_its_way:
            if stops:
                # A stop may be said again: the track may have started
                # since the first one. A pause may not. The speaker's last
                # report may be of the track before, and a key pressed
                # while the new one loads may do nothing, or start it.
                await self._async_quiet(speaker)
            # Whatever starts yet is stopped, or paused, on sight.
            self._watch(speaker)
        elif not told:
            await self._async_quiet(speaker)

    def _holding(self) -> str | None:
        """Return the speaker that has, or may have, a track from us."""
        if self._last_sent is not None:
            return self._last_sent.speaker
        # No speaker is known to, but a play call of ours is still running.
        return next(iter(self._calls), None)

    def _watch(self, speaker: str) -> None:
        """Stop a speaker if it starts playing within a short while.

        For a stop that may have come before the track did: a speaker that
        loads a track does not always hear a stop, and a call that was
        cancelled does not always stop loading.

        The speaker is told when it reports playing, and not again on a
        report that may be from before it was told: only after it has
        reported something else in between. A pause that toggles is so
        never pressed twice for one start, and a press that came too early,
        on the last moments of the track before, is made good.
        """
        self._unwatch(speaker)
        ready = True

        @callback
        def _seen(event: Event[EventStateChangedData]) -> None:
            nonlocal ready
            state = event.data["new_state"]
            if state is None or state.state != MediaPlayerState.PLAYING:
                ready = True
                return
            if not ready:
                return
            ready = False
            self._entry.async_create_background_task(
                self.hass,
                self._async_quiet(speaker),
                name=f"{DOMAIN} stop {speaker} on sight",
                eager_start=True,
            )

        @callback
        def _over(_now: datetime) -> None:
            self._unwatch(speaker)

        self._watches[speaker] = (
            async_track_state_change_event(self.hass, [speaker], _seen),
            async_call_later(self.hass, WATCH_TIME, _over),
        )
        # A speaker that is only asked now and then may be playing already.
        # Asked now, it says so now, and not at its next turn.
        self._entry.async_create_background_task(
            self.hass,
            async_update_entity(self.hass, speaker),
            name=f"{DOMAIN} ask {speaker}",
        )

    def _unwatch(self, speaker: str) -> None:
        """Stop watching a speaker."""
        if (watch := self._watches.pop(speaker, None)) is not None:
            for unsub in watch:
                unsub()

    async def _async_start(self, index: int, *, own: bool = False) -> None:
        """Have the speaker play the track at a place in the queue.

        `own` says that nobody asked: the queue goes on by itself.
        """
        if self._removed:
            return
        speaker = self._require_speaker()
        track = self._queue[index]
        # Taken at once, before anything is waited for: a command that comes
        # while this one waits counts from here, and the last one wins.
        command = self._new_command(own=own)
        self._index = index
        self._cancel_timer()
        session = _Session(track=track, speaker=speaker)
        self._session = session
        self.async_write_ha_state()
        async with self._gate:
            await self._async_release(speaker, stop=False)
            if command != self._command:
                # Overtaken while it waited: the later command decides.
                if self._session is session:
                    # The later command has yet to ask SOUND, and may come
                    # to nothing. This track was never sent: it is not
                    # left as if it were on its way.
                    self._end_session()
                    self.async_write_ha_state()
                return
            # A track is wanted there again: it is not to be stopped on
            # sight. Only here, when it is this command's turn: a Stop that
            # was still at work until now set its watch as it finished.
            self._unwatch(speaker)
            state = self.hass.states.get(speaker)
            session.busy_before = state is not None and state.state == MediaPlayerState.PLAYING
            session.taken = taken = self.hass.loop.create_future()
            session.calling = True
            self._calls[speaker] = session
            self._last_sent = session
            # No `extra`: the speaker gets what the media browser gives it.
            # The call runs on its own, because some speakers return from
            # it only when the track is over.
            call = self._entry.async_create_background_task(
                self.hass,
                self._async_tell(
                    speaker,
                    SERVICE_PLAY_MEDIA,
                    **{
                        ATTR_MEDIA_CONTENT_ID: address_of(
                            self._entry.entry_id, "track", track.track_id
                        ),
                        ATTR_MEDIA_CONTENT_TYPE: MediaType.MUSIC,
                    },
                ),
                name=f"{DOMAIN} play on {speaker}",
                eager_start=True,
            )
            session.call = call
            call.add_done_callback(partial(self._call_ended, session))
            if not taken.done():
                session.unsub_wait = async_call_later(
                    self.hass, SEND_WAIT, partial(self._wait_over, session)
                )
        # Resolved by the call's end, by a "playing" that counts, or by the
        # wait running out. What follows from any of them is done there,
        # not here: whoever asked for the track may be gone by then.
        await taken
        if command != self._command:
            # Called off meanwhile. Nothing to tell whoever asked.
            return
        if call.done() and not call.cancelled() and (err := call.exception()) is not None:
            if not isinstance(err, HomeAssistantError):
                raise err
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="cannot_start",
                translation_placeholders={"speaker": self._name_of(speaker), "error": str(err)},
            ) from err

    def _mark_taken(self, session: _Session, now: datetime) -> None:
        """The speaker has the track: follow it from here, and let the sender go."""
        if session.sent_at is None:
            session.sent_at = now
            if session.unsub_wait is not None:
                session.unsub_wait()
                session.unsub_wait = None
            if self._session is session:
                self._taken(session, now)
        if session.taken is not None and not session.taken.done():
            session.taken.set_result(None)

    @callback
    def _wait_over(self, session: _Session, _now: datetime) -> None:
        """Neither returned nor playing after all that time.

        It is taken to be playing inside the call, or to be an ordinary
        speaker that is slow: the end of the call will tell.
        """
        session.unsub_wait = None
        self._mark_taken(session, dt_util.utcnow())
        if self._session is session:
            self.async_write_ha_state()

    def _taken(self, session: _Session, now: datetime) -> None:
        """Count what the speaker plays from here, and look again in a while."""
        session.sent_at = now
        session.played = 0.0
        state = self.hass.states.get(session.speaker)
        playing = state is not None and state.state == MediaPlayerState.PLAYING
        session.playing_since = now if playing else None
        self._check_later(START_TIMEOUT)

    @callback
    def _call_ended(self, session: _Session, call: asyncio.Task[None]) -> None:
        """The speaker returned from the play call."""
        speaker = session.speaker
        if self._calls.get(speaker) is session:
            del self._calls[speaker]
        session.calling = False
        failed = None if call.cancelled() else call.exception()
        now = dt_util.utcnow()
        current = self._session is session
        if session.sent_at is None:
            # It returned before it was taken to be playing: the usual way.
            if call.cancelled() or failed is not None:
                if current:
                    self._end_session()
                    self.async_write_ha_state()
                if session.unsub_wait is not None:
                    session.unsub_wait()
                    session.unsub_wait = None
                if session.taken is not None and not session.taken.done():
                    # The sender wakes, and reads the failure off the call.
                    session.taken.set_result(None)
                return
            self._mark_taken(session, now)
            if current:
                self.async_write_ha_state()
            return
        if call.cancelled():
            return
        if (
            failed is None
            and session.played_in_call
            and session.position(now) >= SEND_WAIT.total_seconds()
        ):
            # It reported playing for longer than any speaker takes to
            # accept a track, all of it inside the call. Remembered, whether
            # or not this track is still the one being followed.
            self._inside.add(speaker)
        if not current:
            return
        if failed is not None:
            _LOGGER.warning("%s stopped playing: %s", self._name_of(speaker), failed)
            self._end_session()
            self.async_write_ha_state()
            return
        state = self.hass.states.get(speaker)
        still_playing = state is not None and state.state in (
            MediaPlayerState.PLAYING,
            MediaPlayerState.BUFFERING,
        )
        known = speaker in self._inside
        if known or session.played_in_call:
            # It may have played inside the call. It was busy with the track
            # for as long as the call took, whatever it reported meanwhile.
            through = max(session.position(now), (now - session.sent_at).total_seconds())
            if self._finished(session, through):
                session.stop_clock(now)
                session.played = through
                self._track_stopped(session, now)
                self.async_write_ha_state()
                return
            if known and not still_playing:
                # A speaker known to play inside its call, done before the
                # track's end: it was stopped on the speaker itself.
                self._end_session()
                self.async_write_ha_state()
                return
            if known:
                # It plays on after its call returned: not one of those
                # after all.
                self._inside.discard(speaker)
            # Not a whole track, so nothing is concluded: the plain rules
            # decide, from what the speaker reports.
            if not still_playing:
                self._check_later(SETTLE_TIME)
            self.async_write_ha_state()
            return
        # No playing reported during the call, so the track was taken only
        # because the wait ran out: a long call. An ordinary speaker that
        # was slow to take the track starts playing now, and is followed
        # from here. One that plays inside its call without a word stays
        # silent: the check that follows counts the call.
        session.silent_call = (now - session.sent_at).total_seconds()
        self._taken(session, now)
        self.async_write_ha_state()

    def _require_speaker(self) -> str:
        """Return the speaker to play on.

        The chosen one, as long as it is on offer. With none ever chosen and
        only one on offer, that one. A speaker that was chosen and is no
        longer on offer is not swapped for another: music does not move to
        another room by itself.
        """
        if (chosen := self._chosen()) is not None:
            return chosen
        if self._speaker is None:
            speakers = list(self._speakers().values())
            if len(speakers) == 1:
                self._speaker = speakers[0]
                self._follow_speaker()
                return self._speaker
        raise ServiceValidationError(translation_domain=DOMAIN, translation_key="no_speaker")

    def _name_of(self, entity_id: str) -> str:
        """Return the name a speaker goes by."""
        state = self.hass.states.get(entity_id)
        return state.name if state is not None else entity_id

    # What Home Assistant shows.

    @property
    @override
    def state(self) -> MediaPlayerState:
        """Return what the player is doing."""
        session = self._session
        if session is None:
            return MediaPlayerState.IDLE
        speaker = self.hass.states.get(session.speaker)
        value = speaker.state if speaker is not None else None
        if session.sent_at is None:
            # The track is on its way. What the speaker shows is the track
            # before, if anything, and is not ours to show.
            return MediaPlayerState.BUFFERING
        if value in (MediaPlayerState.PLAYING, MediaPlayerState.PAUSED):
            return MediaPlayerState(value)
        return MediaPlayerState.BUFFERING

    @property
    @override
    def supported_features(self) -> MediaPlayerEntityFeature:
        """Return what the player can do: its own part, and the speaker's.

        Pause stays on offer for a speaker that plays inside its call,
        though it stops the track there (`pause_stops` says so): Home
        Assistant refuses a pause the player does not offer, and "pause the
        music" must not leave such a speaker playing.
        """
        return _ALWAYS | (MediaPlayerEntityFeature(self._speaker_features()) & _FROM_SPEAKER)

    def _pause_stops(self) -> bool:
        """Whether a pause now would stop the track instead of holding it."""
        session = self._session
        if session is not None:
            return session.sent_at is None or session.inside_call
        # Nothing plays: say what a pause would do on the chosen speaker.
        return self._chosen() in self._inside

    @property
    @override
    def source_list(self) -> list[str]:
        """Return the speakers on offer."""
        self._names = self._speakers()
        return list(self._names)

    @property
    @override
    def source(self) -> str | None:
        """Return the chosen speaker, by its name in the list of sources.

        None while the speaker is not on offer: a name that is not in the
        list would leave every picker showing a speaker that is not it.
        """
        if not self._speaker:
            return None
        for name, entity_id in self._speakers().items():
            if entity_id == self._speaker:
                return name
        return None

    @property
    @override
    def volume_level(self) -> float | None:
        """Return the volume of the chosen speaker."""
        state = self._speaker_state()
        return _number(state.attributes.get(ATTR_MEDIA_VOLUME_LEVEL)) if state else None

    @property
    @override
    def is_volume_muted(self) -> bool | None:
        """Return whether the chosen speaker is muted."""
        state = self._speaker_state()
        muted = state.attributes.get(ATTR_MEDIA_VOLUME_MUTED) if state else None
        return muted if isinstance(muted, bool) else None

    @property
    @override
    def shuffle(self) -> bool:
        """Return whether the queue is shuffled."""
        return self._shuffle

    @property
    @override
    def repeat(self) -> RepeatMode:
        """Return what happens at the end of a track or of the queue."""
        return self._repeat

    def _current(self) -> Track | None:
        """Return the track that is playing, or that Play would start."""
        if self._index is None or self._index >= len(self._queue):
            return None
        return self._queue[self._index]

    @property
    @override
    def media_content_id(self) -> str | None:
        """Return the current track as the media browser names it. No token is in it."""
        track = self._current()
        return address_of(self._entry.entry_id, "track", track.track_id) if track else None

    @property
    @override
    def media_title(self) -> str | None:
        """Return the title of the current track."""
        track = self._current()
        return track.title if track else None

    @property
    @override
    def media_artist(self) -> str | None:
        """Return the artist of the current track."""
        track = self._current()
        return track.artist if track else None

    @property
    @override
    def media_album_name(self) -> str | None:
        """Return the album of the current track."""
        track = self._current()
        return track.album if track else None

    @property
    @override
    def media_track(self) -> int | None:
        """Return the number of the current track on its album."""
        track = self._current()
        return track.number if track else None

    @property
    @override
    def media_image_url(self) -> str | None:
        """Return where the cover of the current track is."""
        track = self._current()
        return self._library.artwork_url(track) if track else None

    @property
    @override
    def media_duration(self) -> int | None:
        """Return the length of the current track, in seconds."""
        track = self._current()
        if track is None:
            return None
        length = track.duration
        if length is None and self._session is not None:
            length = self._session.reported_duration
        return round(length) if length else None

    def _speaker_position(self) -> tuple[float, datetime] | None:
        """Return the position the speaker itself reports, and when it was true."""
        session = self._session
        state = self.hass.states.get(session.speaker) if session else None
        if state is None or state.state not in _ACTIVE:
            return None
        position = _number(state.attributes.get(ATTR_MEDIA_POSITION))
        at = state.attributes.get(ATTR_MEDIA_POSITION_UPDATED_AT)
        if isinstance(at, str):
            at = dt_util.parse_datetime(at)
        if position is None or not isinstance(at, datetime):
            return None
        return position, at

    @property
    @override
    def media_position(self) -> int | None:
        """Return how far into the track the speaker is."""
        session = self._session
        if session is None:
            return None
        if (reported := self._speaker_position()) is not None:
            return round(reported[0])
        return round(session.played)

    @property
    @override
    def media_position_updated_at(self) -> datetime | None:
        """Return when the position was true."""
        session = self._session
        if session is None:
            return None
        if (reported := self._speaker_position()) is not None:
            return reported[1]
        # Our own count: true since the clock last started, or right now.
        return session.playing_since or session.sent_at

    @property
    @override
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the place in the queue, and which entity the speaker is."""
        return {
            ATTR_QUEUE_POSITION: self._index + 1 if self._current() else None,
            ATTR_QUEUE_SIZE: len(self._queue),
            ATTR_SPEAKER: self._speaker,
            ATTR_PAUSE_STOPS: self._pause_stops(),
        }

    # Commands.

    @override
    async def async_select_source(self, source: str) -> None:
        """Choose the speaker. What is playing moves there, from the top of the track."""
        speakers = self._speakers()
        speaker = speakers.get(source)
        if speaker is None and source in speakers.values():
            speaker = source
        if speaker is None:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="unknown_speaker",
                translation_placeholders={"speaker": source},
            )
        if speaker == self._speaker:
            return
        session, previous = self._session, self._speaker
        # What was playing moves along. Also when an earlier move is still
        # under way and has ended the session: the last speaker chosen gets
        # the track.
        moving = session is not None or self._moving
        self._new_command()
        self._moving = moving
        self._end_session()
        self._speaker = speaker
        self._follow_speaker()
        self.async_write_ha_state()
        if previous:
            async with self._gate:
                # Looked at only now: a command before this one may have
                # dealt with it while this one waited.
                if previous == self._holding():
                    # The old speaker lets go of what it has from us: a
                    # track that is playing, and one it is still opening.
                    # With nothing playing it is told nothing: what it
                    # plays by now may not be ours. A play call of ours
                    # that still runs there is ended all the same. A
                    # speaker that was only chosen, and never sent
                    # anything, is left alone.
                    await self._async_release(previous, stop=moving)
                    # Either way the hold on it ends with the choice.
                    self._last_sent = None
        if not self._moving or self._index is None:
            # Nothing was playing, or a later command took over: every
            # command but another change of speaker ends the move.
            return
        self._moving = False
        await self._async_start(self._index)

    @override
    async def async_play_media(
        self, media_type: MediaType | str, media_id: str, **kwargs: Any
    ) -> None:
        """Play a track, an album, an artist or the recent list from the library."""
        if self.coordinator.key_scope == SCOPE_NONE:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="no_key")
        place = split_media_id(media_id)
        if place is None:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="not_in_library"
            )
        entry_id, kind, args = place
        self._refuse_another_server(entry_id, ServiceValidationError)
        enqueue = kwargs.get(ATTR_MEDIA_ENQUEUE) or MediaPlayerEnqueue.REPLACE
        starts = enqueue in (MediaPlayerEnqueue.REPLACE, MediaPlayerEnqueue.PLAY)
        # Counted before SOUND is asked, which may take a while: a Stop that
        # comes meanwhile is the later command, and wins. The queue moving
        # on by itself meanwhile is no command, and does not.
        if starts:
            self._new_command()
        asked = self._asked
        try:
            tracks = await self._library.tracks(kind, args)
        except SoundAuthError as err:
            self._entry.async_start_reauth(self.hass)
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="key_refused"
            ) from err
        except SoundError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="cannot_browse",
                translation_placeholders={"error": str(err)},
            ) from err
        if tracks is None:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="place_not_playable"
            )
        if starts and asked != self._asked:
            # Overtaken while SOUND was asked: the later command decides.
            return
        if not tracks:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="nothing_there")
        self._require_speaker()

        first = 0
        start = (kwargs.get(ATTR_MEDIA_EXTRA) or {}).get(EXTRA_START)
        if isinstance(start, str) and (wanted := split_media_id(start)) is not None:
            ids = [track.track_id for track in tracks]
            if wanted[1] == "track" and len(wanted[2]) == 1 and wanted[2][0] in ids:
                first = ids.index(wanted[2][0])

        index = self._index
        if enqueue == MediaPlayerEnqueue.REPLACE or index is None or self._current() is None:
            await self._async_start(self._set_queue(tracks, first))
            return
        self._unshuffled.extend(tracks)
        if enqueue == MediaPlayerEnqueue.ADD:
            added_at = len(self._queue)
            self._queue.extend(tracks)
        else:
            added_at = index + 1
            self._queue[added_at:added_at] = tracks
        if enqueue == MediaPlayerEnqueue.PLAY or self._session is None:
            # Asked to play now, or nothing is playing: start what was added.
            await self._async_start(added_at)
            return
        self.async_write_ha_state()

    def _set_queue(self, tracks: list[Track], first: int) -> int:
        """Replace the queue, and return the place of the track to start with."""
        self._unshuffled = list(tracks)
        if self._shuffle:
            rest = tracks[:first] + tracks[first + 1 :]
            _shuffle(rest)
            self._queue = [tracks[first], *rest]
            return 0
        self._queue = list(tracks)
        return first

    @override
    async def async_media_play(self) -> None:
        """Go on after a pause, or start the current track of the queue."""
        session = self._session
        if session is not None:
            state = self.hass.states.get(session.speaker)
            if state is not None and state.state == MediaPlayerState.PAUSED:
                await self._async_tell(session.speaker, SERVICE_MEDIA_PLAY)
            return
        index = self._index
        if index is None or self._current() is None:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="nothing_queued"
            )
        await self._async_start(index)

    @override
    async def async_media_pause(self) -> None:
        """Pause the speaker.

        Where a pause would not hold the track, the track is stopped and
        its place kept, and Play starts it again from its beginning: on a
        speaker that plays inside its call, where a pause ends the call,
        and while a track is still on its way, where there is nothing to
        pause yet and the track would start regardless.
        """
        session = self._session
        if session is None:
            return
        if self._pause_stops():
            await self.async_media_stop()
            return
        await self._async_tell(session.speaker, SERVICE_MEDIA_PAUSE)

    @override
    async def async_media_stop(self) -> None:
        """Stop the speaker. The queue and the place in it are kept."""
        self._new_command()
        # End the session first, so the speaker going idle starts nothing.
        self._end_session()
        self.async_write_ha_state()
        async with self._gate:
            # Not the speaker of the session, which may be one that was
            # chosen a moment ago and has nothing yet: the one that has a
            # track from us. Looked at only now, because a command before
            # this one may have stopped it while this one waited, and a
            # pause that toggles must not be pressed for that again.
            speaker = self._holding()
            if speaker is None:
                # Nothing of ours is anywhere to stop.
                return
            await self._async_release(speaker, stop=True)
            self._last_sent = None

    @override
    async def async_media_next_track(self) -> None:
        """Play the next track of the queue."""
        if self._index is None:
            return
        following = self._index + 1
        if following >= len(self._queue):
            if self._repeat != RepeatMode.ALL:
                return
            following = 0
        await self._async_start(following)

    @override
    async def async_media_previous_track(self) -> None:
        """Play the track before, or this one again when it is well under way."""
        if self._index is None:
            return
        session = self._session
        under_way = session is not None and session.position(dt_util.utcnow()) > RESTART_AFTER
        await self._async_start(self._index if under_way or self._index == 0 else self._index - 1)

    @override
    async def async_media_seek(self, position: float) -> None:
        """Jump to a place in the track."""
        session = self._session
        if session is None:
            return
        await self._async_tell(
            session.speaker, SERVICE_MEDIA_SEEK, **{ATTR_MEDIA_SEEK_POSITION: position}
        )
        # Our own count of what was played follows the jump.
        now = dt_util.utcnow()
        session.played = max(0.0, position)
        if session.playing_since is not None:
            session.playing_since = now
        self.async_write_ha_state()

    @override
    async def async_set_volume_level(self, volume: float) -> None:
        """Set the volume of the chosen speaker."""
        await self._async_tell(
            self._require_speaker(), SERVICE_VOLUME_SET, **{ATTR_MEDIA_VOLUME_LEVEL: volume}
        )

    @override
    async def async_volume_up(self) -> None:
        """Turn the chosen speaker up by its own step."""
        await self._async_tell(self._require_speaker(), SERVICE_VOLUME_UP)

    @override
    async def async_volume_down(self) -> None:
        """Turn the chosen speaker down by its own step."""
        await self._async_tell(self._require_speaker(), SERVICE_VOLUME_DOWN)

    @override
    async def async_mute_volume(self, mute: bool) -> None:
        """Mute or unmute the chosen speaker."""
        await self._async_tell(
            self._require_speaker(), SERVICE_VOLUME_MUTE, **{ATTR_MEDIA_VOLUME_MUTED: mute}
        )

    @override
    async def async_clear_playlist(self) -> None:
        """Empty the queue, and stop what is playing from it."""
        self._queue = []
        self._unshuffled = []
        self._index = None
        await self.async_media_stop()

    @override
    async def async_set_shuffle(self, shuffle: bool) -> None:
        """Shuffle what is left of the queue, or put it back in order."""
        self._shuffle = shuffle
        current = self._current()
        if current is not None:
            if shuffle and self._index is not None:
                # By place, not by track: the same track may be queued twice.
                rest = self._queue[: self._index] + self._queue[self._index + 1 :]
                _shuffle(rest)
                self._queue = [current, *rest]
                self._index = 0
            elif not shuffle:
                self._queue = list(self._unshuffled)
                self._index = next(
                    (place for place, track in enumerate(self._queue) if track is current), 0
                )
        self.async_write_ha_state()

    @override
    async def async_set_repeat(self, repeat: RepeatMode) -> None:
        """Choose what happens at the end of a track or of the queue."""
        self._repeat = RepeatMode(repeat)
        self.async_write_ha_state()

    @override
    async def async_browse_media(
        self,
        media_content_type: MediaType | str | None = None,
        media_content_id: str | None = None,
    ) -> BrowseMedia:
        """Return a place in the library, with what can be played whole marked so."""
        if self.coordinator.key_scope == SCOPE_NONE:
            # The same words as under Media, and SOUND is not asked.
            raise BrowseError(translation_domain=DOMAIN, translation_key="no_key")
        place = split_media_id(media_content_id) if media_content_id else ("", "", [])
        if place is None:
            raise BrowseError(translation_domain=DOMAIN, translation_key="unknown_item")
        entry_id, kind, args = place
        self._refuse_another_server(entry_id, BrowseError)
        if not kind:
            return self._library.menu(self._entry.title, root=False)
        try:
            found = await self._library.browse(
                kind, args, play_folders=True, cover=self._cover_address
            )
        except SoundAuthError as err:
            self._entry.async_start_reauth(self.hass)
            raise BrowseError(translation_domain=DOMAIN, translation_key="key_refused") from err
        except SoundError as err:
            raise BrowseError(
                translation_domain=DOMAIN,
                translation_key="cannot_browse",
                translation_placeholders={"error": str(err)},
            ) from err
        if found is None:
            raise BrowseError(translation_domain=DOMAIN, translation_key="unknown_item")
        return found

    def _refuse_another_server(self, entry_id: str, error: type[HomeAssistantError]) -> None:
        """Refuse a place in the library of another SOUND server that is set up.

        This player would ask its own server for it. An address whose server
        is gone, as in an old automation, is taken to mean this one.
        """
        if entry_id and entry_id != self._entry.entry_id:
            others = self.hass.config_entries.async_loaded_entries(DOMAIN)
            if any(other.entry_id == entry_id for other in others):
                raise error(translation_domain=DOMAIN, translation_key="another_server")

    def _cover_address(self, artwork_hash: str | None) -> str | None:
        """Return an address on Home Assistant for a cover.

        The card and the media browser then load covers from Home Assistant,
        which fetches them from SOUND: the browser itself never calls SOUND,
        and covers show away from home.
        """
        if not artwork_hash or not _COVER_HASH.fullmatch(artwork_hash):
            return None
        return self.get_browse_image_url(MediaType.MUSIC, _COVER, media_image_id=artwork_hash)

    @override
    async def async_get_browse_image(
        self,
        media_content_type: str,
        media_content_id: str,
        media_image_id: str | None = None,
    ) -> tuple[bytes | None, str | None]:
        """Fetch a cover from SOUND for a browser.

        Only a cover hash is taken, never an address: this must not become a
        way to fetch anything else on the network. SOUND serves covers to
        anyone, so the key is not sent.
        """
        if (
            media_content_id != _COVER
            or not media_image_id
            or not _COVER_HASH.fullmatch(media_image_id)
        ):
            return None, None
        address = self.coordinator.client.artwork_url(media_image_id)
        return await self._async_fetch_image(address) if address else (None, None)
