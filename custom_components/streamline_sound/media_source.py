"""Expose the library of a SOUND server as a media source.

`library.py` says what the identifiers look like. A media source plays one
item for each request, so here only a track can be played; the player
(`media_player.py`) plays an album or an artist.
"""

from typing import override

from homeassistant.components.media_player import BrowseError, MediaClass, MediaType
from homeassistant.components.media_source import (
    BrowseMediaSource,
    MediaSource,
    MediaSourceItem,
    PlayMedia,
    Unresolvable,
)
from homeassistant.core import HomeAssistant

from .api import SoundAuthError, SoundError, SoundNotFoundError
from .const import CONF_QUALITY, DEFAULT_QUALITY, DOMAIN, SCOPE_NONE
from .coordinator import SoundConfigEntry
from .library import split_identifier


async def async_get_media_source(hass: HomeAssistant) -> SoundMediaSource:
    """Set up the SOUND media source."""
    return SoundMediaSource(hass)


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
        entry_id, kind, args = split_identifier(item.identifier)
        if kind != "track" or len(args) != 1:
            raise Unresolvable(translation_domain=DOMAIN, translation_key="not_playable")
        entry = self._entry(entry_id)
        if entry is None:
            raise Unresolvable(translation_domain=DOMAIN, translation_key="server_not_available")
        client = entry.runtime_data.client
        quality = entry.options.get(CONF_QUALITY, DEFAULT_QUALITY)
        try:
            artifacts = await client.get_artifacts(args[0])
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
                return entries[0].runtime_data.library.menu("SOUND", root=True)
            return BrowseMediaSource(
                domain=DOMAIN,
                identifier=None,
                media_class=MediaClass.APP,
                media_content_type=MediaType.MUSIC,
                title="SOUND",
                can_play=False,
                can_expand=True,
                children_media_class=MediaClass.DIRECTORY,
                children=[
                    BrowseMediaSource(
                        domain=DOMAIN,
                        identifier=entry.entry_id,
                        media_class=MediaClass.DIRECTORY,
                        media_content_type=MediaType.MUSIC,
                        title=entry.title,
                        can_play=False,
                        can_expand=True,
                    )
                    for entry in entries
                ],
            )

        entry_id, kind, args = split_identifier(item.identifier)
        entry = self._entry(entry_id)
        if entry is None:
            raise BrowseError(translation_domain=DOMAIN, translation_key="server_not_available")
        library = entry.runtime_data.library
        if not kind and not args:
            return library.menu(entry.title, root=False)
        try:
            found = await library.browse(kind, args)
        except SoundAuthError as err:
            entry.async_start_reauth(self.hass)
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
