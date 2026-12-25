"""The library of one SOUND server, as Home Assistant shows and plays it.

The media source and the player both use it, so a place in the library has
one identifier whichever of them names it. Identifiers are paths:
`<entry id>/<kind>/<argument>/...`, each argument encoded so a name with a
slash stays one segment.

    <entry>                      the server's menu
    <entry>/artists/<page>       one page of artists
    <entry>/artist/<name>        the albums of an artist
    <entry>/artist/<name>/<album> the tracks of that artist on an album
    <entry>/albums/<page>        one page of albums
    <entry>/album/<artist>/<album> the tracks of an album
    <entry>/recent               the tracks added most recently
    <entry>/track/<track id>     one track

SOUND is asked only when a person opens or plays one of these, never on a
timer.
"""

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import unquote

from homeassistant.components.media_player import MediaClass, MediaType
from homeassistant.components.media_source import URI_SCHEME, BrowseMediaSource

from .api import MAX_PAGE_SIZE, SoundClient, segment
from .const import DOMAIN

RECENT_LIMIT = 100

# How many track rows are remembered from the listings people open, so a
# track picked from one can be shown by name without asking SOUND again.
REMEMBERED_TRACKS = 5000

_PREFIX = f"{URI_SCHEME}{DOMAIN}"


@dataclass(frozen=True, slots=True)
class Track:
    """What the player needs to know about one track."""

    track_id: str
    title: str
    artist: str | None = None
    album: str | None = None
    duration: float | None = None
    number: int | None = None
    artwork: str | None = None


@dataclass(frozen=True, slots=True)
class _Look:
    """How a listing is dressed for whoever asked for it."""

    # Whether an album, an artist and the recent list are marked playable.
    play_folders: bool
    # Turns a cover hash into the address the browser loads the cover from.
    cover: Callable[[str | None], str | None]


def join(entry_id: str, *parts: str | int) -> str:
    """Build an identifier."""
    return "/".join([entry_id, *(segment(str(part)) for part in parts)])


def address_of(entry_id: str, *parts: str | int) -> str:
    """Build the `media-source://` address of a place in the library."""
    return f"{_PREFIX}/{join(entry_id, *parts)}"


def split_identifier(identifier: str) -> tuple[str, str, list[str]]:
    """Split an identifier into its entry id, its kind and its arguments."""
    parts = identifier.split("/")
    kind = parts[1] if len(parts) > 1 else ""
    return parts[0], kind, [unquote(part) for part in parts[2:]]


def split_media_id(value: str) -> tuple[str, str, list[str]] | None:
    """Split a `media-source://` address of this integration, or return None."""
    if value == _PREFIX:
        return "", "", []
    if not value.startswith(f"{_PREFIX}/"):
        return None
    return split_identifier(value[len(_PREFIX) + 1 :])


def _folder(
    identifier: str,
    title: str,
    *,
    media_class: MediaClass = MediaClass.DIRECTORY,
    children_media_class: MediaClass | None = None,
    thumbnail: str | None = None,
    children: list[BrowseMediaSource] | None = None,
    can_play: bool = False,
) -> BrowseMediaSource:
    """Return something that can be opened."""
    return BrowseMediaSource(
        domain=DOMAIN,
        identifier=identifier,
        media_class=media_class,
        media_content_type=MediaType.MUSIC,
        title=title,
        can_play=can_play,
        can_expand=True,
        children_media_class=children_media_class,
        thumbnail=thumbnail,
        children=children,
    )


def _artwork_hash(row: dict[str, Any]) -> str | None:
    """Return a track's cover hash. SOUND sends it as `/artwork/<hash>`."""
    artwork = row.get("artwork")
    if isinstance(artwork, str) and artwork:
        return artwork.rsplit("/", 1)[-1] or None
    return None


def _track_order(row: dict[str, Any]) -> tuple[int, int, str]:
    """Sort tracks as they come on the album."""
    disc = row.get("disc")
    number = row.get("trackNumber")
    return (
        disc if isinstance(disc, int) else 1,
        number if isinstance(number, int) else 0,
        str(row.get("title") or ""),
    )


def _album_of(row: dict[str, Any]) -> str:
    """Return the album a row is filed under."""
    return str(row.get("album") or "Unknown Album")


def _albums(rows: list[dict[str, Any]]) -> list[tuple[str, list[dict[str, Any]]]]:
    """Group an artist's tracks by album, oldest album first."""
    albums: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        albums.setdefault(_album_of(row), []).append(row)

    def _order(item: tuple[str, list[dict[str, Any]]]) -> tuple[int, str]:
        years = [row["year"] for row in item[1] if isinstance(row.get("year"), int)]
        return (min(years) if years else 9999, item[0].casefold())

    return sorted(albums.items(), key=_order)


def _track_id(row: dict[str, Any]) -> str | None:
    """Return the id a row is played by, or None for a row with none."""
    # `track_id` is the stable id SOUND prefers. Its library rows carry only
    # `id` today, which is the track's path on the server.
    track_id = row.get("track_id") or row.get("id")
    return track_id if isinstance(track_id, str) and track_id else None


def _as_track(row: dict[str, Any]) -> Track | None:
    """Read a library row."""
    track_id = _track_id(row)
    if track_id is None:
        return None
    duration = row.get("duration")
    number = row.get("trackNumber")
    artist, album = row.get("artist"), row.get("album")
    return Track(
        track_id=track_id,
        title=str(row.get("title") or "Unknown title"),
        artist=artist if isinstance(artist, str) and artist else None,
        album=album if isinstance(album, str) and album else None,
        duration=(
            float(duration)
            if isinstance(duration, (int, float))
            and not isinstance(duration, bool)
            and duration > 0
            else None
        ),
        number=number if isinstance(number, int) and number > 0 else None,
        artwork=_artwork_hash(row),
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


class Library:
    """Browse one SOUND server, and name the tracks of a place in it."""

    def __init__(self, client: SoundClient, entry_id: str) -> None:
        """Initialize the library."""
        self._client = client
        self._entry_id = entry_id
        self._remembered: dict[str, Track] = {}

    def menu(self, title: str, *, root: bool) -> BrowseMediaSource:
        """Return the server's top level. SOUND is not asked for it."""
        entry_id = self._entry_id
        children = [
            _folder(
                join(entry_id, "artists", 1), "Artists", children_media_class=MediaClass.ARTIST
            ),
            _folder(join(entry_id, "albums", 1), "Albums", children_media_class=MediaClass.ALBUM),
            _folder(
                join(entry_id, "recent"), "Recently added", children_media_class=MediaClass.TRACK
            ),
        ]
        return BrowseMediaSource(
            domain=DOMAIN,
            identifier=None if root else entry_id,
            media_class=MediaClass.APP if root else MediaClass.DIRECTORY,
            media_content_type=MediaType.MUSIC,
            title=title,
            can_play=False,
            can_expand=True,
            children_media_class=MediaClass.DIRECTORY,
            children=children,
        )

    async def browse(
        self,
        kind: str,
        args: list[str],
        *,
        play_folders: bool = False,
        cover: Callable[[str | None], str | None] | None = None,
    ) -> BrowseMediaSource | None:
        """Return what is at a place in the library, or None when there is no such place.

        `play_folders` marks an album, an artist and the recent list as
        playable. Only the player can play more than one track, so only it
        asks for that. `cover` turns a cover hash into an address; left out,
        covers are loaded straight from the SOUND server.
        """
        look = _Look(play_folders, cover or self._client.artwork_url)
        match kind, args:
            case "artists", [page]:
                return await self._artists(_page(page))
            case "artist", [artist]:
                return await self._artist(artist, look)
            case "artist", [artist, album]:
                return await self._artist_album(artist, album, look)
            case "albums", [page]:
                return await self._albums(_page(page), look)
            case "album", [artist, album]:
                return await self._album(artist, album, look)
            case "recent", []:
                return await self._recent(look)
        return None

    async def tracks(self, kind: str, args: list[str]) -> list[Track] | None:
        """Return the tracks of a place, in playing order, or None when it cannot be played."""
        match kind, args:
            case "track", [track_id]:
                return [self.track(track_id)]
            case "album", [artist, album]:
                payload = await self._client.get_album_tracks(artist, album)
                rows = sorted(_rows(payload, "tracks"), key=_track_order)
            case "artist", [artist, album]:
                payload = await self._client.get_artist_tracks(artist)
                rows = sorted(
                    (row for row in _rows(payload, "tracks") if _album_of(row) == album),
                    key=_track_order,
                )
            case "artist", [artist]:
                payload = await self._client.get_artist_tracks(artist)
                rows = [
                    row
                    for _album, of_album in _albums(_rows(payload, "tracks"))
                    for row in sorted(of_album, key=_track_order)
                ]
            case "recent", []:
                rows = _rows(await self._client.get_recently_added(RECENT_LIMIT), "tracks")
            case _:
                return None
        return [track for row in rows if (track := self._remember(row)) is not None]

    def track(self, track_id: str) -> Track:
        """Return a track by its id.

        A track seen in a listing is known by name. Any other is named after
        its file, because SOUND's id for a track is its path.
        """
        known = self._remembered.get(track_id)
        if known is not None:
            return known
        return Track(track_id=track_id, title=PurePosixPath(track_id).stem or track_id)

    def artwork_url(self, track: Track) -> str | None:
        """Return the address of a track's cover."""
        return self._client.artwork_url(track.artwork)

    def _remember(self, row: dict[str, Any]) -> Track | None:
        """Read a row and keep it for `track`."""
        track = _as_track(row)
        if track is None:
            return None
        self._remembered.pop(track.track_id, None)
        self._remembered[track.track_id] = track
        while len(self._remembered) > REMEMBERED_TRACKS:
            del self._remembered[next(iter(self._remembered))]
        return track

    def _track(self, row: dict[str, Any], title: str, look: _Look) -> BrowseMediaSource | None:
        """Return a playable track, or None for a row with no id."""
        track = self._remember(row)
        if track is None:
            return None
        return BrowseMediaSource(
            domain=DOMAIN,
            identifier=join(self._entry_id, "track", track.track_id),
            media_class=MediaClass.TRACK,
            media_content_type=MediaType.MUSIC,
            title=title,
            can_play=True,
            can_expand=False,
            thumbnail=look.cover(track.artwork),
        )

    def _album_tracks(self, rows: list[dict[str, Any]], look: _Look) -> list[BrowseMediaSource]:
        """Return an album's tracks in album order."""
        children = []
        for row in sorted(rows, key=_track_order):
            number = row.get("trackNumber")
            title = str(row.get("title") or "Unknown title")
            if isinstance(number, int) and number > 0:
                title = f"{number}. {title}"
            if (child := self._track(row, title, look)) is not None:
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

    async def _artists(self, page: int) -> BrowseMediaSource:
        """Return one page of artists."""
        entry_id = self._entry_id
        payload = await self._client.get_artists(page)
        children = [
            _folder(
                join(entry_id, "artist", row["name"]),
                row["name"],
                media_class=MediaClass.ARTIST,
                children_media_class=MediaClass.ALBUM,
            )
            for row in _rows(payload, "artists")
            if isinstance(row.get("name"), str) and row["name"]
        ]
        children += self._more(join(entry_id, "artists", page + 1), payload, "artists")
        return _folder(
            join(entry_id, "artists", page),
            "Artists",
            children_media_class=MediaClass.ARTIST,
            children=children,
        )

    async def _albums(self, page: int, look: _Look) -> BrowseMediaSource:
        """Return one page of albums."""
        entry_id = self._entry_id
        payload = await self._client.get_albums(page)
        children = []
        for row in _rows(payload, "albums"):
            artist, album = row.get("artist"), row.get("album")
            if not isinstance(artist, str) or not isinstance(album, str) or not album:
                continue
            children.append(
                _folder(
                    join(entry_id, "album", artist, album),
                    f"{album} ({artist})" if artist else album,
                    media_class=MediaClass.ALBUM,
                    children_media_class=MediaClass.TRACK,
                    thumbnail=look.cover(
                        found if isinstance(found := row.get("artwork_hash"), str) else None
                    ),
                    can_play=look.play_folders,
                )
            )
        children += self._more(join(entry_id, "albums", page + 1), payload, "albums")
        return _folder(
            join(entry_id, "albums", page),
            "Albums",
            children_media_class=MediaClass.ALBUM,
            children=children,
        )

    async def _artist(self, artist: str, look: _Look) -> BrowseMediaSource:
        """Return the albums of an artist, oldest first."""
        entry_id = self._entry_id
        payload = await self._client.get_artist_tracks(artist)
        children = []
        for album, rows in _albums(_rows(payload, "tracks")):
            cover = next((found for row in rows if (found := _artwork_hash(row))), None)
            children.append(
                _folder(
                    join(entry_id, "artist", artist, album),
                    album,
                    media_class=MediaClass.ALBUM,
                    children_media_class=MediaClass.TRACK,
                    thumbnail=look.cover(cover),
                    can_play=look.play_folders,
                )
            )
        return _folder(
            join(entry_id, "artist", artist),
            artist,
            media_class=MediaClass.ARTIST,
            children_media_class=MediaClass.ALBUM,
            children=children,
            can_play=look.play_folders,
        )

    async def _artist_album(self, artist: str, album: str, look: _Look) -> BrowseMediaSource:
        """Return the tracks of an artist that are on one album."""
        payload = await self._client.get_artist_tracks(artist)
        rows = [row for row in _rows(payload, "tracks") if _album_of(row) == album]
        return _folder(
            join(self._entry_id, "artist", artist, album),
            album,
            media_class=MediaClass.ALBUM,
            children_media_class=MediaClass.TRACK,
            children=self._album_tracks(rows, look),
            can_play=look.play_folders,
        )

    async def _album(self, artist: str, album: str, look: _Look) -> BrowseMediaSource:
        """Return the tracks of an album."""
        payload = await self._client.get_album_tracks(artist, album)
        return _folder(
            join(self._entry_id, "album", artist, album),
            album,
            media_class=MediaClass.ALBUM,
            children_media_class=MediaClass.TRACK,
            children=self._album_tracks(_rows(payload, "tracks"), look),
            can_play=look.play_folders,
        )

    async def _recent(self, look: _Look) -> BrowseMediaSource:
        """Return the tracks added most recently, newest first as SOUND sends them."""
        payload = await self._client.get_recently_added(RECENT_LIMIT)
        children = []
        for row in _rows(payload, "tracks"):
            title = (
                f"{row.get('artist') or 'Unknown Artist'} - {row.get('title') or 'Unknown title'}"
            )
            if (child := self._track(row, title, look)) is not None:
                children.append(child)
        return _folder(
            join(self._entry_id, "recent"),
            "Recently added",
            children_media_class=MediaClass.TRACK,
            children=children,
            can_play=look.play_folders,
        )
