"""Expose the library of a SOUND server as a media source.

Identifiers are paths: `<entry id>/<kind>/<argument>/...`, each argument
encoded so a name with a slash stays one segment.

    <entry>                      the server's menu
    <entry>/artists/<page>       one page of artists
    <entry>/artist/<name>        the albums of an artist
    <entry>/artist/<name>/<album> the tracks of that artist on an album
    <entry>/albums/<page>        one page of albums
    <entry>/album/<artist>/<album> the tracks of an album
    <entry>/recent               the tracks added most recently
    <entry>/track/<track id>     one track, playable

SOUND is asked only when a person opens one of these, never on a timer.
"""

from typing import Any, override
from urllib.parse import unquote

from homeassistant.components.media_player import BrowseError, MediaClass, MediaType
from homeassistant.components.media_source import (
    BrowseMediaSource,
    MediaSource,
    MediaSourceItem,
    PlayMedia,
    Unresolvable,
)
from homeassistant.core import HomeAssistant

from .api import (
    MAX_PAGE_SIZE,
    SoundAuthError,
    SoundClient,
    SoundError,
    SoundNotFoundError,
    segment,
)
from .const import CONF_QUALITY, DEFAULT_QUALITY, DOMAIN, SCOPE_NONE
from .coordinator import SoundConfigEntry

RECENT_LIMIT = 100


async def async_get_media_source(hass: HomeAssistant) -> SoundMediaSource:
    """Set up the SOUND media source."""
    return SoundMediaSource(hass)


def _join(entry_id: str, *parts: str | int) -> str:
    """Build an identifier."""
    return "/".join([entry_id, *(segment(str(part)) for part in parts)])


def _folder(
    identifier: str,
    title: str,
    *,
    media_class: MediaClass = MediaClass.DIRECTORY,
    children_media_class: MediaClass | None = None,
    thumbnail: str | None = None,
    children: list[BrowseMediaSource] | None = None,
) -> BrowseMediaSource:
    """Return something that can be opened."""
    return BrowseMediaSource(
        domain=DOMAIN,
        identifier=identifier,
        media_class=media_class,
        media_content_type=MediaType.MUSIC,
        title=title,
        can_play=False,
        can_expand=True,
        children_media_class=children_media_class,
        thumbnail=thumbnail,
        children=children,
    )


def _artwork_hash(track: dict[str, Any]) -> str | None:
    """Return a track's cover hash. SOUND sends it as `/artwork/<hash>`."""
    artwork = track.get("artwork")
    if isinstance(artwork, str) and artwork:
        return artwork.rsplit("/", 1)[-1] or None
    return None


def _track_order(track: dict[str, Any]) -> tuple[int, int, str]:
    """Sort tracks as they come on the album."""
    disc = track.get("disc")
    number = track.get("trackNumber")
    return (
        disc if isinstance(disc, int) else 1,
        number if isinstance(number, int) else 0,
        str(track.get("title") or ""),
    )


class SoundMediaSource(MediaSource):
    """Browse and play the libraries of the configured SOUND servers."""

    name = "SOUND"

    def __init__(self, hass: HomeAssistant) -> None:
        """Initialize the media source."""
        super().__init__(DOMAIN)
        self.hass = hass

    def _entries(self) -> list[SoundConfigEntry]:
        """Return the loaded servers that have a key."""
        return [
            entry
            for entry in self.hass.config_entries.async_loaded_entries(DOMAIN)
            if entry.runtime_data.key_scope != SCOPE_NONE
        ]

    def _entry(self, entry_id: str) -> SoundConfigEntry | None:
        """Find the server an identifier names.

        An identifier saved in an automation outlives the entry it was made
        with. When its server is gone and exactly one is set up, that one is
        meant.
        """
        entries = self._entries()
        for entry in entries:
            if entry.entry_id == entry_id:
                return entry
        return entries[0] if len(entries) == 1 else None

    @override
    async def async_resolve_media(self, item: MediaSourceItem) -> PlayMedia:
        """Turn a track into an address a speaker can play.

        The address carries SOUND's stream token: good for this one track,
        for two hours. The configured key never leaves Home Assistant.
        """
        parts = item.identifier.split("/")
        if len(parts) != 3 or parts[1] != "track":
            raise Unresolvable(translation_domain=DOMAIN, translation_key="not_playable")
        entry = self._entry(parts[0])
        if entry is None:
            raise Unresolvable(translation_domain=DOMAIN, translation_key="server_not_available")
        client = entry.runtime_data.client
        quality = entry.options.get(CONF_QUALITY, DEFAULT_QUALITY)
        try:
            artifacts = await client.get_artifacts(unquote(parts[2]))
            stream = client.select_stream(artifacts, quality)
        except SoundNotFoundError as err:
            raise Unresolvable(
                translation_domain=DOMAIN, translation_key="track_not_found"
            ) from err
        except SoundAuthError as err:
            entry.async_start_reauth(self.hass)
            raise Unresolvable(translation_domain=DOMAIN, translation_key="key_refused") from err
        except SoundError as err:
            raise Unresolvable(
                translation_domain=DOMAIN,
                translation_key="cannot_play",
                translation_placeholders={"error": str(err)},
            ) from err
        return PlayMedia(stream.url, stream.mime)

    @override
    async def async_browse_media(self, item: MediaSourceItem) -> BrowseMediaSource:
        """Return what is at a place in the library."""
        entries = self._entries()
        if not item.identifier:
            if not entries:
                # SOUND is listed under Media as soon as the integration is
                # loaded. Without a key, say why there is nothing to show.
                raise BrowseError(translation_domain=DOMAIN, translation_key="no_key")
            if len(entries) == 1:
                return self._menu(entries[0], root=True)
            return BrowseMediaSource(
                domain=DOMAIN,
                identifier=None,
                media_class=MediaClass.APP,
                media_content_type=MediaType.MUSIC,
                title="SOUND",
                can_play=False,
                can_expand=True,
                children_media_class=MediaClass.DIRECTORY,
                children=[_folder(entry.entry_id, entry.title) for entry in entries],
            )

        parts = item.identifier.split("/")
        entry = self._entry(parts[0])
        if entry is None:
            raise BrowseError(translation_domain=DOMAIN, translation_key="server_not_available")
        kind = parts[1] if len(parts) > 1 else ""
        args = [unquote(part) for part in parts[2:]]
        client = entry.runtime_data.client
        entry_id = entry.entry_id
        try:
            match kind, args:
                case "", []:
                    return self._menu(entry, root=False)
                case "artists", [page]:
                    return await self._artists(client, entry_id, _page(page))
                case "artist", [artist]:
                    return await self._artist(client, entry_id, artist)
                case "artist", [artist, album]:
                    return await self._artist_album(client, entry_id, artist, album)
                case "albums", [page]:
                    return await self._albums(client, entry_id, _page(page))
                case "album", [artist, album]:
                    return await self._album(client, entry_id, artist, album)
                case "recent", []:
                    return await self._recent(client, entry_id)
        except SoundAuthError as err:
            entry.async_start_reauth(self.hass)
            raise BrowseError(translation_domain=DOMAIN, translation_key="key_refused") from err
        except SoundError as err:
            raise BrowseError(
                translation_domain=DOMAIN,
                translation_key="cannot_browse",
                translation_placeholders={"error": str(err)},
            ) from err
        raise BrowseError(translation_domain=DOMAIN, translation_key="unknown_item")

    def _menu(self, entry: SoundConfigEntry, *, root: bool) -> BrowseMediaSource:
        """Return a server's top level."""
        entry_id = entry.entry_id
        children = [
            _folder(
                _join(entry_id, "artists", 1), "Artists", children_media_class=MediaClass.ARTIST
            ),
            _folder(_join(entry_id, "albums", 1), "Albums", children_media_class=MediaClass.ALBUM),
            _folder(
                _join(entry_id, "recent"), "Recently added", children_media_class=MediaClass.TRACK
            ),
        ]
        return BrowseMediaSource(
            domain=DOMAIN,
            identifier=None if root else entry_id,
            media_class=MediaClass.APP if root else MediaClass.DIRECTORY,
            media_content_type=MediaType.MUSIC,
            title="SOUND" if root else entry.title,
            can_play=False,
            can_expand=True,
            children_media_class=MediaClass.DIRECTORY,
            children=children,
        )

    def _track(
        self, client: SoundClient, entry_id: str, track: dict[str, Any], title: str
    ) -> BrowseMediaSource | None:
        """Return a playable track, or None for a row with no id."""
        # `track_id` is the stable id SOUND prefers. Its library rows carry
        # only `id` today, which is the track's path on the server.
        track_id = track.get("track_id") or track.get("id")
        if not isinstance(track_id, str) or not track_id:
            return None
        return BrowseMediaSource(
            domain=DOMAIN,
            identifier=_join(entry_id, "track", track_id),
            media_class=MediaClass.TRACK,
            media_content_type=MediaType.MUSIC,
            title=title,
            can_play=True,
            can_expand=False,
            thumbnail=client.artwork_url(_artwork_hash(track)),
        )

    def _album_tracks(
        self, client: SoundClient, entry_id: str, tracks: list[dict[str, Any]]
    ) -> list[BrowseMediaSource]:
        """Return an album's tracks in album order."""
        children = []
        for track in sorted(tracks, key=_track_order):
            number = track.get("trackNumber")
            title = str(track.get("title") or "Unknown title")
            if isinstance(number, int) and number > 0:
                title = f"{number}. {title}"
            if (child := self._track(client, entry_id, track, title)) is not None:
                children.append(child)
        return children

    def _more(self, identifier: str, payload: dict[str, Any], what: str) -> list[BrowseMediaSource]:
        """Return a "next page" folder when a listing has more rows."""
        if not payload.get("hasMore"):
            return []
        page = payload.get("page") if isinstance(payload.get("page"), int) else 1
        limit = payload.get("limit") if isinstance(payload.get("limit"), int) else MAX_PAGE_SIZE
        total = payload.get("total")
        first = page * limit + 1
        last = min((page + 1) * limit, total) if isinstance(total, int) else (page + 1) * limit
        return [_folder(identifier, f"More {what} ({first} to {last})")]

    async def _artists(self, client: SoundClient, entry_id: str, page: int) -> BrowseMediaSource:
        """Return one page of artists."""
        payload = await client.get_artists(page)
        children = [
            _folder(
                _join(entry_id, "artist", row["name"]),
                row["name"],
                media_class=MediaClass.ARTIST,
                children_media_class=MediaClass.ALBUM,
            )
            for row in _rows(payload, "artists")
            if isinstance(row.get("name"), str) and row["name"]
        ]
        children += self._more(_join(entry_id, "artists", page + 1), payload, "artists")
        return _folder(
            _join(entry_id, "artists", page),
            "Artists",
            children_media_class=MediaClass.ARTIST,
            children=children,
        )

    async def _albums(self, client: SoundClient, entry_id: str, page: int) -> BrowseMediaSource:
        """Return one page of albums."""
        payload = await client.get_albums(page)
        children = []
        for row in _rows(payload, "albums"):
            artist, album = row.get("artist"), row.get("album")
            if not isinstance(artist, str) or not isinstance(album, str) or not album:
                continue
            children.append(
                _folder(
                    _join(entry_id, "album", artist, album),
                    f"{album} ({artist})" if artist else album,
                    media_class=MediaClass.ALBUM,
                    children_media_class=MediaClass.TRACK,
                    thumbnail=client.artwork_url(row.get("artwork_hash")),
                )
            )
        children += self._more(_join(entry_id, "albums", page + 1), payload, "albums")
        return _folder(
            _join(entry_id, "albums", page),
            "Albums",
            children_media_class=MediaClass.ALBUM,
            children=children,
        )

    async def _artist(self, client: SoundClient, entry_id: str, artist: str) -> BrowseMediaSource:
        """Return the albums of an artist, oldest first."""
        payload = await client.get_artist_tracks(artist)
        albums: dict[str, list[dict[str, Any]]] = {}
        for track in _rows(payload, "tracks"):
            albums.setdefault(str(track.get("album") or "Unknown Album"), []).append(track)

        def _order(item: tuple[str, list[dict[str, Any]]]) -> tuple[int, str]:
            years = [t["year"] for t in item[1] if isinstance(t.get("year"), int)]
            return (min(years) if years else 9999, item[0].casefold())

        children = []
        for album, tracks in sorted(albums.items(), key=_order):
            cover = next((h for t in tracks if (h := _artwork_hash(t))), None)
            children.append(
                _folder(
                    _join(entry_id, "artist", artist, album),
                    album,
                    media_class=MediaClass.ALBUM,
                    children_media_class=MediaClass.TRACK,
                    thumbnail=client.artwork_url(cover),
                )
            )
        return _folder(
            _join(entry_id, "artist", artist),
            artist,
            media_class=MediaClass.ARTIST,
            children_media_class=MediaClass.ALBUM,
            children=children,
        )

    async def _artist_album(
        self, client: SoundClient, entry_id: str, artist: str, album: str
    ) -> BrowseMediaSource:
        """Return the tracks of an artist that are on one album."""
        payload = await client.get_artist_tracks(artist)
        tracks = [
            track
            for track in _rows(payload, "tracks")
            if str(track.get("album") or "Unknown Album") == album
        ]
        return _folder(
            _join(entry_id, "artist", artist, album),
            album,
            media_class=MediaClass.ALBUM,
            children_media_class=MediaClass.TRACK,
            children=self._album_tracks(client, entry_id, tracks),
        )

    async def _album(
        self, client: SoundClient, entry_id: str, artist: str, album: str
    ) -> BrowseMediaSource:
        """Return the tracks of an album."""
        payload = await client.get_album_tracks(artist, album)
        return _folder(
            _join(entry_id, "album", artist, album),
            album,
            media_class=MediaClass.ALBUM,
            children_media_class=MediaClass.TRACK,
            children=self._album_tracks(client, entry_id, _rows(payload, "tracks")),
        )

    async def _recent(self, client: SoundClient, entry_id: str) -> BrowseMediaSource:
        """Return the tracks added most recently, newest first as SOUND sends them."""
        payload = await client.get_recently_added(RECENT_LIMIT)
        children = []
        for track in _rows(payload, "tracks"):
            title = f"{track.get('artist') or 'Unknown Artist'} - {track.get('title') or 'Unknown title'}"
            if (child := self._track(client, entry_id, track, title)) is not None:
                children.append(child)
        return _folder(
            _join(entry_id, "recent"),
            "Recently added",
            children_media_class=MediaClass.TRACK,
            children=children,
        )


def _page(value: str) -> int:
    """Read a page number out of an identifier."""
    try:
        return max(1, int(value))
    except ValueError:
        return 1


def _rows(payload: dict[str, Any], key: str) -> list[dict[str, Any]]:
    """Return the rows of a listing, dropping anything that is not an object."""
    rows = payload.get(key)
    return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []
