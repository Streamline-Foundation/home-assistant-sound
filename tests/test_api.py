"""Tests for the SOUND client."""

import copy

import aiohttp
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
import pytest

from custom_components.streamline_sound.api import (
    QUALITY_HIGH,
    QUALITY_LOSSLESS,
    QUALITY_LOW,
    SoundAuthError,
    SoundClient,
    SoundConnectionError,
    SoundForbiddenError,
    SoundNotFoundError,
    SoundResponseError,
    normalize_base_url,
)

from .conftest import (
    BASE_URL,
    LIMITED_KEY,
    OWNER_KEY,
    STREAM_TOKEN,
    TRACK_PATH,
    TRACK_PATH_ENCODED,
    SoundServer,
    load,
)


def client(hass: HomeAssistant, key: str | None = OWNER_KEY) -> SoundClient:
    """Return a client for the mocked server."""
    return SoundClient(async_get_clientsession(hass), BASE_URL, key)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("http://192.168.1.50:51823", "http://192.168.1.50:51823"),
        ("  http://SOUND.local:51823/  ", "http://sound.local:51823"),
        ("192.168.1.50:51823", "http://192.168.1.50:51823"),
        ("https://sound.example.org", "https://sound.example.org"),
        ("https://example.org/sound/", "https://example.org/sound"),
        ("http://[FD00::1]:51823", "http://[fd00::1]:51823"),
    ],
)
def test_normalize_base_url(value: str, expected: str) -> None:
    """An address is brought to one spelling."""
    assert normalize_base_url(value) == expected


@pytest.mark.parametrize(
    "value",
    [
        "",
        "ftp://sound.local",
        "http://",
        "http://user:secret@sound.local:51823",
        "http://sound.local:51823/?key=abc",
        "http://sound.local:51823/#frag",
    ],
)
def test_normalize_base_url_refuses(value: str) -> None:
    """Anything that is not a plain http or https address is refused."""
    with pytest.raises(ValueError):
        normalize_base_url(value)


async def test_public_reads_carry_no_key(hass: HomeAssistant, sound: SoundServer) -> None:
    """The routes anyone may read are asked without the key."""
    api = client(hass)
    await api.get_health()
    await api.get_generation()
    for path in ("/health", "/api/library/generation"):
        ((_url, headers),) = sound.calls(path)
        assert "x-api-key" not in headers


async def test_keyed_reads_carry_the_key_in_a_header(
    hass: HomeAssistant, sound: SoundServer
) -> None:
    """A route that needs a key gets it in the header, never in the address."""
    api = client(hass)
    await api.get_status()
    await api.get_library_stats()
    await api.get_artists(1)
    for path in ("/api/status", "/api/library/stats", "/api/library/artists"):
        ((url, headers),) = sound.calls(path)
        assert headers["x-api-key"] == OWNER_KEY
        assert OWNER_KEY not in str(url)


async def test_keyed_read_without_a_key_makes_no_request(
    hass: HomeAssistant, sound: SoundServer
) -> None:
    """Without a key, a keyed route is not asked at all."""
    with pytest.raises(SoundAuthError):
        await client(hass, None).get_library_stats()
    assert sound.calls() == []


async def test_path_segments_are_encoded_once(hass: HomeAssistant, sound: SoundServer) -> None:
    """Names and ids with slashes, colons, hashes and spaces stay one segment."""
    api = client(hass)
    await api.get_artist_tracks("Big Star")
    await api.get_album_tracks("Big Star", "#1 Record")
    await api.get_artifacts(TRACK_PATH)
    paths = [url.raw_path for url, _ in sound.calls()]
    assert paths == [
        "/api/library/artists/Big%20Star/tracks",
        "/api/library/albums/Big%20Star%3A%3A%231%20Record/tracks",
        f"/api/v1/tracks/{TRACK_PATH_ENCODED}/artifacts",
    ]


async def test_a_name_with_a_slash_and_a_percent(hass: HomeAssistant, sound: SoundServer) -> None:
    """A slash or a percent sign in a name is encoded, not sent raw."""
    sound.route(
        "/api/library/artists/AC%2FDC/tracks", "playback", {"artist": "AC/DC", "tracks": []}
    )
    sound.route("/api/library/artists/100%25/tracks", "playback", {"artist": "100%", "tracks": []})
    api = client(hass)
    assert (await api.get_artist_tracks("AC/DC"))["artist"] == "AC/DC"
    assert (await api.get_artist_tracks("100%"))["artist"] == "100%"


async def test_paging_parameters(hass: HomeAssistant, sound: SoundServer) -> None:
    """Listings ask for one page of at most 200 rows, albums without singles."""
    api = client(hass)
    await api.get_artists(2)
    await api.get_albums(1)
    ((artists_url, _),) = sound.calls("/api/library/artists")
    ((albums_url, _),) = sound.calls("/api/library/albums")
    assert dict(artists_url.query) == {"page": "2", "limit": "200"}
    assert dict(albums_url.query) == {"page": "1", "limit": "200", "singles": "exclude"}


async def test_status_codes_become_errors(hass: HomeAssistant, sound: SoundServer) -> None:
    """Each refusal SOUND can give has its own error."""
    with pytest.raises(SoundAuthError):
        await client(hass, "wrong-wrong-wrong").get_status()
    with pytest.raises(SoundForbiddenError):
        await client(hass, LIMITED_KEY).get_scan_status()
    with pytest.raises(SoundNotFoundError):
        await client(hass).get_artifacts("no-such-track")
    sound.route("/api/status", "playback", (500, {"error": "Status check failed"}))
    with pytest.raises(SoundResponseError):
        await client(hass).get_status()


async def test_connection_failures(hass: HomeAssistant, sound: SoundServer) -> None:
    """A server that is down, or too slow, is a connection error."""
    sound.down = True
    with pytest.raises(SoundConnectionError):
        await client(hass).get_health()
    sound.down = False
    sound.route("/health", "open", TimeoutError())
    with pytest.raises(SoundConnectionError):
        await client(hass).get_health()
    sound.route("/health", "open", aiohttp.ClientPayloadError("cut off"))
    with pytest.raises(SoundConnectionError):
        await client(hass).get_health()


async def test_something_else_answers(hass: HomeAssistant, sound: SoundServer) -> None:
    """A web server that is not SOUND is told apart."""
    sound.route("/health", "open", {"status": "ok"})
    with pytest.raises(SoundResponseError):
        await client(hass).get_health()
    sound.route("/health", "open", (200, ["not", "an", "object"]))
    with pytest.raises(SoundResponseError):
        await client(hass).get_health()


def offline_client(key: str | None = OWNER_KEY) -> SoundClient:
    """Return a client for the tests that make no request."""
    return SoundClient(None, BASE_URL, key)  # type: ignore[arg-type]


def _artifacts(key: str = OWNER_KEY) -> dict:
    """Return the artifacts answer as SOUND gives it to `key`."""
    data = load("artifacts")
    for stream in data["streams"]:
        stream["url"] = stream["url"].replace("__CALLER_KEY__", key)
    return data


@pytest.mark.parametrize(
    ("quality", "stream_id", "mime"),
    [
        (QUALITY_HIGH, "http-high", "audio/mpeg"),
        (QUALITY_LOSSLESS, "http-lossless", "audio/flac"),
        (QUALITY_LOW, "http-low", "audio/mpeg"),
        ("something-else", "http-high", "audio/mpeg"),
    ],
)
def test_select_stream_by_quality(quality: str, stream_id: str, mime: str) -> None:
    """Each quality picks its own address, with the token and without the key."""
    stream = offline_client().select_stream(_artifacts(), quality)
    assert stream.stream_id == stream_id
    assert stream.mime == mime
    assert f"token={STREAM_TOKEN}" in stream.url
    assert OWNER_KEY not in stream.url


def test_select_stream_falls_back() -> None:
    """A lossy source has no lossless address: the high one is used."""
    data = _artifacts()
    data["streams"] = [s for s in data["streams"] if s["id"] != "http-lossless"]
    assert offline_client().select_stream(data, QUALITY_LOSSLESS).stream_id == "http-high"


def test_the_address_with_the_key_is_never_chosen() -> None:
    """With only the key-carrying addresses on offer, nothing is handed out.

    `http-mobile` carries the caller's key, the HLS and LAN entries put the
    token in a key parameter. A speaker gets none of them.
    """
    data = _artifacts()
    data["streams"] = [
        s for s in data["streams"] if s["id"] in ("http-mobile", "hls-hq", "lan-lossless")
    ]
    with pytest.raises(SoundResponseError):
        offline_client().select_stream(data, QUALITY_HIGH)


@pytest.mark.parametrize(
    "url",
    [
        # The key in a parameter SOUND reads a key from.
        f"{BASE_URL}/api/v1/tracks/x/stream?quality=high&token=a.b.c&key={OWNER_KEY}",
        f"{BASE_URL}/api/v1/tracks/x/stream?token=a.b.c&api_key=anything",
        f"{BASE_URL}/api/v1/tracks/x/stream?token=a.b.c&apiKey=anything",
        # The key anywhere at all, even as the token.
        f"{BASE_URL}/api/v1/tracks/x/stream?quality=high&token={OWNER_KEY}",
        f"{BASE_URL}/api/v1/tracks/{OWNER_KEY}/stream?token=a.b.c",
        # No token: the speaker could not play it, and something is off.
        f"{BASE_URL}/api/v1/tracks/x/stream?quality=high",
        # Not an address a speaker can fetch.
        "file:///etc/passwd?token=a.b.c",
        "/api/v1/tracks/x/stream?token=a.b.c",
    ],
)
def test_an_unsafe_address_is_refused(url: str) -> None:
    """An address that carries a key, or no token, never leaves the client."""
    data = copy.deepcopy(_artifacts())
    data["streams"] = [{"id": "http-high", "mime": "audio/mpeg", "url": url}]
    with pytest.raises(SoundResponseError):
        offline_client().select_stream(data, QUALITY_HIGH)


def test_select_stream_with_a_broken_answer() -> None:
    """An answer with no usable streams is an error, not a crash."""
    for streams in (None, [], ["text"], [{"id": 3}], [{"id": "http-high"}]):
        with pytest.raises(SoundResponseError):
            offline_client().select_stream({"streams": streams}, QUALITY_HIGH)


def test_artwork_url() -> None:
    """Covers are read from the route SOUND serves without a key."""
    api = offline_client()
    assert api.artwork_url("aaaa1111") == f"{BASE_URL}/api/sound/artwork/aaaa1111"
    assert api.artwork_url(None) is None
    assert api.artwork_url("") is None


def test_the_mobile_address_is_never_chosen_even_if_it_looks_harmless() -> None:
    """`http-mobile` is not on the list at all, whatever its address holds.

    SOUND builds that address around the caller's key. If a later SOUND
    version changed its shape, the list is what still keeps it out.
    """
    data = {
        "streams": [
            {
                "id": "http-mobile",
                "mime": "audio/mpeg",
                "url": f"{BASE_URL}/api/stream/mobile/a.flac?token={STREAM_TOKEN}",
            }
        ]
    }
    for quality in (QUALITY_HIGH, QUALITY_LOSSLESS, QUALITY_LOW):
        with pytest.raises(SoundResponseError):
            offline_client().select_stream(data, quality)
