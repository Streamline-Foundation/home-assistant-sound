"""Tests for the media source."""

from typing import Any

from homeassistant.components import media_source
from homeassistant.components.media_player import BrowseError, MediaClass
from homeassistant.components.media_source import Unresolvable
from homeassistant.config_entries import SOURCE_REAUTH
from homeassistant.const import CONF_URL
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component
import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.streamline_sound.const import (
    CONF_KEY_SCOPE,
    CONF_QUALITY,
    DOMAIN,
    SCOPE_LIMITED,
    SCOPE_NONE,
    SCOPE_OWNER,
)

from .conftest import (
    BASE_URL,
    LIMITED_KEY,
    OWNER_KEY,
    STREAM_TOKEN,
    TRACK_PATH_ENCODED,
    SoundServer,
    load,
)

ROOT = f"media-source://{DOMAIN}"
TRACK_UUID = "11111111-2222-3333-4444-555555555555"


@pytest.fixture(autouse=True)
async def _media_source(hass: HomeAssistant) -> None:
    assert await async_setup_component(hass, "media_source", {})


def _uri(entry: MockConfigEntry, *parts: str) -> str:
    return "/".join([ROOT, entry.entry_id, *parts])


async def _browse(hass: HomeAssistant, uri: str) -> Any:
    return await media_source.async_browse_media(hass, uri)


async def test_root_with_one_server(hass: HomeAssistant, setup_entry: Any) -> None:
    """With one server its menu is the top level."""
    entry = await setup_entry(SCOPE_LIMITED)
    root = await _browse(hass, ROOT)
    assert root.title == "SOUND"
    assert [child.title for child in root.children] == ["Artists", "Albums", "Recently added"]
    assert [child.media_content_id for child in root.children] == [
        _uri(entry, "artists", "1"),
        _uri(entry, "albums", "1"),
        _uri(entry, "recent"),
    ]
    assert all(child.can_expand and not child.can_play for child in root.children)


async def test_root_with_two_servers(
    hass: HomeAssistant, setup_entry: Any, sound: SoundServer
) -> None:
    """With two servers the top level lists them, and only those with a key."""
    first = await setup_entry(SCOPE_OWNER)
    second = MockConfigEntry(
        domain=DOMAIN,
        title="SOUND (cabin)",
        data={CONF_URL: f"{BASE_URL}/cabin", CONF_KEY_SCOPE: SCOPE_NONE},
    )
    sound.route("/cabin/health", "open", load("health"))
    sound.route("/cabin/api/library/generation", "open", load("generation"))
    second.add_to_hass(hass)
    await hass.config_entries.async_setup(second.entry_id)
    await hass.async_block_till_done()

    # The keyless one cannot be browsed, so only one is left: its menu shows.
    root = await _browse(hass, ROOT)
    assert [child.title for child in root.children] == ["Artists", "Albums", "Recently added"]

    hass.config_entries.async_update_entry(
        second,
        data={CONF_URL: f"{BASE_URL}/cabin", CONF_KEY_SCOPE: SCOPE_LIMITED, "api_key": LIMITED_KEY},
    )
    await hass.config_entries.async_reload(second.entry_id)
    await hass.async_block_till_done()
    root = await _browse(hass, ROOT)
    assert [child.title for child in root.children] == ["SOUND (sound.test)", "SOUND (cabin)"]
    menu = await _browse(hass, f"{ROOT}/{first.entry_id}")
    assert menu.title == "SOUND (sound.test)"
    assert [child.title for child in menu.children] == ["Artists", "Albums", "Recently added"]


async def test_no_server_with_a_key(
    hass: HomeAssistant, setup_entry: Any, sound: SoundServer
) -> None:
    """Without a key the top level says a key is needed, and SOUND is not asked.

    Home Assistant lists SOUND under Media whether or not there is a key. An
    empty folder there reads as an empty library (seen in the first trial on
    a real Home Assistant, 2026-12-23).
    """
    entry = await setup_entry(SCOPE_NONE)
    before = len(sound.calls())
    with pytest.raises(BrowseError) as raised:
        await _browse(hass, ROOT)
    assert raised.value.translation_key == "no_key"
    assert "needs a key" in str(raised.value)
    with pytest.raises(BrowseError) as raised:
        await _browse(hass, _uri(entry, "artists", "1"))
    assert raised.value.translation_key == "server_not_available"
    assert len(sound.calls()) == before


async def test_artists_are_paged(hass: HomeAssistant, setup_entry: Any) -> None:
    """A page of artists ends with a way to the next page."""
    entry = await setup_entry(SCOPE_LIMITED)
    page = await _browse(hass, _uri(entry, "artists", "1"))
    assert [child.title for child in page.children] == [
        "AC/DC",
        "Big Star",
        "More artists (201 to 400)",
    ]
    assert page.children[0].media_content_id == _uri(entry, "artist", "AC%2FDC")
    assert page.children[0].media_class == MediaClass.ARTIST
    assert page.children[-1].media_content_id == _uri(entry, "artists", "2")

    second = await _browse(hass, page.children[-1].media_content_id)
    assert [child.title for child in second.children] == ["ZZ Top", "More artists (401 to 402)"]


async def test_artist_shows_albums_oldest_first(hass: HomeAssistant, setup_entry: Any) -> None:
    """An artist opens to albums by year, untagged tracks last."""
    entry = await setup_entry(SCOPE_LIMITED)
    artist = await _browse(hass, _uri(entry, "artist", "Big%20Star"))
    assert artist.title == "Big Star"
    assert [child.title for child in artist.children] == [
        "#1 Record",
        "Radio City",
        "Unknown Album",
    ]
    assert artist.children[0].media_content_id == _uri(
        entry, "artist", "Big%20Star", "%231%20Record"
    )
    assert artist.children[0].thumbnail == f"{BASE_URL}/api/sound/artwork/aaaa1111"
    assert artist.children[2].thumbnail is None

    album = await _browse(hass, artist.children[0].media_content_id)
    assert [child.title for child in album.children] == ["1. Feel", "2. The Ballad of El Goodo"]
    assert all(child.can_play and not child.can_expand for child in album.children)
    assert album.children[0].media_class == MediaClass.TRACK
    assert album.children[0].media_content_id == _uri(entry, "track", TRACK_PATH_ENCODED)


async def test_albums_and_album_tracks(
    hass: HomeAssistant, setup_entry: Any, sound: SoundServer
) -> None:
    """The album list opens an album through SOUND's own album key."""
    entry = await setup_entry(SCOPE_LIMITED)
    albums = await _browse(hass, _uri(entry, "albums", "1"))
    assert [child.title for child in albums.children] == [
        "Back in Black (AC/DC)",
        "#1 Record (Big Star)",
    ]
    assert albums.children[0].thumbnail is None
    assert albums.children[1].thumbnail == f"{BASE_URL}/api/sound/artwork/aaaa1111"
    assert albums.children[1].media_content_id == _uri(
        entry, "album", "Big%20Star", "%231%20Record"
    )

    album = await _browse(hass, albums.children[1].media_content_id)
    assert [child.title for child in album.children] == ["1. Feel", "2. The Ballad of El Goodo"]
    assert sound.count("/api/library/albums/Big%20Star%3A%3A%231%20Record/tracks") == 1


async def test_recently_added(hass: HomeAssistant, setup_entry: Any) -> None:
    """Recently added lists tracks in the order SOUND sends them."""
    entry = await setup_entry(SCOPE_LIMITED)
    recent = await _browse(hass, _uri(entry, "recent"))
    assert [child.title for child in recent.children] == [
        "Big Star - September Gurls",
        "Big Star - Feel",
    ]


async def test_rows_that_cannot_be_used_are_left_out(
    hass: HomeAssistant, setup_entry: Any, sound: SoundServer
) -> None:
    """A broken row does not break the listing."""
    entry = await setup_entry(SCOPE_LIMITED)
    sound.route(
        "/api/library/recently-added",
        "playback",
        {
            "tracks": [
                "text",
                {"title": "No id"},
                {"id": "", "title": "Empty id"},
                {"id": "/m/a.mp3"},
            ]
        },
    )
    recent = await _browse(hass, _uri(entry, "recent"))
    assert [child.title for child in recent.children] == ["Unknown Artist - Unknown title"]


@pytest.mark.parametrize(
    ("quality", "expected_quality", "mime"),
    [
        (None, "high", "audio/mpeg"),
        ("lossless", "lossless", "audio/flac"),
        ("low", "low", "audio/mpeg"),
    ],
)
async def test_resolve_gives_the_speaker_a_token_and_never_the_key(
    hass: HomeAssistant,
    setup_entry: Any,
    sound: SoundServer,
    quality: str | None,
    expected_quality: str,
    mime: str,
) -> None:
    """A track resolves to SOUND's one-track address for the chosen quality."""
    entry = await setup_entry(SCOPE_OWNER, options={CONF_QUALITY: quality} if quality else {})
    play = await media_source.async_resolve_media(
        hass, _uri(entry, "track", TRACK_PATH_ENCODED), None
    )
    assert play.url == (
        f"{BASE_URL}/api/v1/tracks/{TRACK_UUID}/stream?quality={expected_quality}&token={STREAM_TOKEN}"
    )
    assert play.mime_type == mime
    assert OWNER_KEY not in play.url
    # The key went to SOUND in a header, once, to fetch the address.
    ((url, headers),) = sound.calls(f"/api/v1/tracks/{TRACK_PATH_ENCODED}/artifacts")
    assert headers["x-api-key"] == OWNER_KEY
    assert OWNER_KEY not in str(url)


async def test_resolve_refuses_when_only_key_addresses_are_offered(
    hass: HomeAssistant, setup_entry: Any, sound: SoundServer
) -> None:
    """If SOUND offered only the address with the key in it, nothing plays."""
    entry = await setup_entry(SCOPE_OWNER)
    artifacts = load("artifacts")
    artifacts["streams"] = [
        {**s, "url": s["url"].replace("__CALLER_KEY__", OWNER_KEY)}
        for s in artifacts["streams"]
        if s["id"] == "http-mobile"
    ]
    sound.route(f"/api/v1/tracks/{TRACK_PATH_ENCODED}/artifacts", "playback", artifacts)
    with pytest.raises(Unresolvable):
        await media_source.async_resolve_media(hass, _uri(entry, "track", TRACK_PATH_ENCODED), None)


async def test_resolve_errors(hass: HomeAssistant, setup_entry: Any, sound: SoundServer) -> None:
    """What cannot be played says so."""
    entry = await setup_entry(SCOPE_OWNER)
    for uri in (
        _uri(entry, "artists", "1"),
        _uri(entry, "track"),
        _uri(entry, "track", "no-such-track"),
        f"{ROOT}/unknown-entry/track/{TRACK_PATH_ENCODED}/extra",
    ):
        with pytest.raises(Unresolvable):
            await media_source.async_resolve_media(hass, uri, None)

    sound.down = True
    with pytest.raises(Unresolvable):
        await media_source.async_resolve_media(hass, _uri(entry, "track", TRACK_PATH_ENCODED), None)


async def test_an_identifier_outlives_its_entry(hass: HomeAssistant, setup_entry: Any) -> None:
    """A saved identifier still works after the server was removed and added again."""
    await setup_entry(SCOPE_OWNER)
    play = await media_source.async_resolve_media(
        hass, f"{ROOT}/an-entry-that-is-gone/track/{TRACK_PATH_ENCODED}", None
    )
    assert f"/api/v1/tracks/{TRACK_UUID}/stream" in play.url


async def test_browse_errors(hass: HomeAssistant, setup_entry: Any, sound: SoundServer) -> None:
    """A place that does not exist, or a server that is down, is a browse error."""
    entry = await setup_entry(SCOPE_OWNER)
    for uri in (_uri(entry, "nothing"), _uri(entry, "artist"), _uri(entry, "album", "only-one")):
        with pytest.raises(BrowseError):
            await _browse(hass, uri)
    sound.down = True
    with pytest.raises(BrowseError):
        await _browse(hass, _uri(entry, "artists", "1"))


async def test_a_refused_key_starts_reauth(
    hass: HomeAssistant, setup_entry: Any, sound: SoundServer
) -> None:
    """Browsing or playing with a key SOUND now refuses asks for a new one."""
    entry = await setup_entry(SCOPE_OWNER)
    sound.owner_key = "rotated-rotated-rotated"
    with pytest.raises(BrowseError):
        await _browse(hass, _uri(entry, "artists", "1"))
    with pytest.raises(Unresolvable):
        await media_source.async_resolve_media(hass, _uri(entry, "track", TRACK_PATH_ENCODED), None)
    await hass.async_block_till_done()
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert [flow["context"]["source"] for flow in flows] == [SOURCE_REAUTH]


async def test_browsing_asks_sound_only_on_demand(
    hass: HomeAssistant, setup_entry: Any, sound: SoundServer
) -> None:
    """Opening the top level costs SOUND nothing."""
    await setup_entry(SCOPE_LIMITED)
    before = len(sound.calls())
    await _browse(hass, ROOT)
    assert len(sound.calls()) == before
