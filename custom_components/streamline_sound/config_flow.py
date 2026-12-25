"""Config flow for the Streamline SOUND integration."""

from collections.abc import Mapping
import logging
from typing import Any, override
from urllib.parse import urlsplit

from homeassistant.config_entries import (
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.const import CONF_API_KEY, CONF_URL
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    EntitySelector,
    EntitySelectorConfig,
    SelectSelector,
    SelectSelectorConfig,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
import probatio

from .api import (
    QUALITIES,
    SoundAuthError,
    SoundClient,
    SoundConnectionError,
    SoundError,
    SoundForbiddenError,
    SoundResponseError,
    normalize_base_url,
)
from .const import (
    CONF_KEY_SCOPE,
    CONF_QUALITY,
    CONF_SPEAKERS,
    DEFAULT_QUALITY,
    DOMAIN,
    SCOPE_LIMITED,
    SCOPE_NONE,
    SCOPE_OWNER,
)
from .coordinator import SoundConfigEntry

_LOGGER = logging.getLogger(__name__)

_URL_FIELD = TextSelector(TextSelectorConfig(type=TextSelectorType.URL))
_KEY_FIELD = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))

STEP_USER_SCHEMA = probatio.Schema(
    {
        probatio.Required(CONF_URL): _URL_FIELD,
        probatio.Optional(probatio.Secret(CONF_API_KEY)): _KEY_FIELD,
    }
)
STEP_REAUTH_SCHEMA = probatio.Schema({probatio.Required(probatio.Secret(CONF_API_KEY)): _KEY_FIELD})


class _Refused(Exception):
    """The input was refused. `reason` is the error key shown on the form."""

    def __init__(self, reason: str) -> None:
        """Remember the reason."""
        super().__init__(reason)
        self.reason = reason


async def _async_validate(
    hass: HomeAssistant, url_input: str, key_input: str | None
) -> dict[str, Any]:
    """Check a server address and an optional key, and return the entry data.

    Three reads at most: `/health` with no key, then `/api/status` and
    `/scan/status` with the key. The last one tells an owner key from a
    limited one: SOUND answers a limited key 403 there.
    """
    try:
        url = normalize_base_url(url_input)
    except ValueError as err:
        raise _Refused("invalid_url") from err
    api_key = (key_input or "").strip() or None
    client = SoundClient(async_get_clientsession(hass), url, api_key)
    try:
        await client.get_health()
    except SoundConnectionError as err:
        raise _Refused("cannot_connect") from err
    except SoundError as err:
        raise _Refused("not_sound") from err

    scope = SCOPE_NONE
    if api_key is not None:
        try:
            await client.get_status()
        except (SoundAuthError, SoundForbiddenError) as err:
            raise _Refused("invalid_auth") from err
        except SoundConnectionError as err:
            raise _Refused("cannot_connect") from err
        except SoundResponseError as err:
            raise _Refused("not_sound") from err
        try:
            await client.get_scan_status()
        except SoundForbiddenError:
            scope = SCOPE_LIMITED
        except SoundAuthError as err:
            raise _Refused("invalid_auth") from err
        except SoundConnectionError as err:
            raise _Refused("cannot_connect") from err
        except SoundError:
            scope = SCOPE_LIMITED
        else:
            scope = SCOPE_OWNER

    data: dict[str, Any] = {CONF_URL: url, CONF_KEY_SCOPE: scope}
    if api_key is not None:
        data[CONF_API_KEY] = api_key
    return data


# The name of the first server. Entity ids are made from it and stay as they
# were made, so it carries no address: `sensor.sound_tracks`, not
# `sensor.sound_192_168_1_50_tracks`.
_FIRST_TITLE = "SOUND"


def _host_title(url: str) -> str:
    """Name an entry after the host it talks to, to tell a second server apart."""
    return f"{_FIRST_TITLE} ({urlsplit(url).hostname})"


class SoundConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Streamline SOUND."""

    VERSION = 1

    @staticmethod
    @callback
    @override
    def async_get_options_flow(config_entry: SoundConfigEntry) -> SoundOptionsFlow:
        """Return the options flow."""
        return SoundOptionsFlow()

    async def _async_checked(
        self, url_input: str, key_input: str | None, errors: dict[str, str]
    ) -> dict[str, Any] | None:
        """Validate, turning a refusal into a form error."""
        try:
            return await _async_validate(self.hass, url_input, key_input)
        except _Refused as err:
            errors["base"] = err.reason
        except Exception:
            _LOGGER.exception("Unexpected error while checking a SOUND server")
            errors["base"] = "unknown"
        return None

    @override
    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Handle a flow started by the user."""
        errors: dict[str, str] = {}
        if user_input is not None:
            data = await self._async_checked(
                user_input[CONF_URL], user_input.get(CONF_API_KEY), errors
            )
            if data is not None:
                # SOUND has no public serial number, so the address is what
                # keeps one server from being added twice.
                self._async_abort_entries_match({CONF_URL: data[CONF_URL]})
                title = (
                    _host_title(data[CONF_URL]) if self._async_current_entries() else _FIRST_TITLE
                )
                return self.async_create_entry(title=title, data=data)

        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(
                STEP_USER_SCHEMA,
                {CONF_URL: (user_input or {}).get(CONF_URL, "")},
            ),
            errors=errors,
        )

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        """Start again after SOUND refused the stored key."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for a key that works."""
        errors: dict[str, str] = {}
        entry = self._get_reauth_entry()
        if user_input is not None:
            data = await self._async_checked(entry.data[CONF_URL], user_input[CONF_API_KEY], errors)
            if data is not None:
                return self.async_update_reload_and_abort(entry, data=data)

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=STEP_REAUTH_SCHEMA,
            errors=errors,
            description_placeholders={"url": entry.data[CONF_URL]},
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change the address or the key of an entry."""
        errors: dict[str, str] = {}
        entry = self._get_reconfigure_entry()
        if user_input is not None:
            data = await self._async_checked(
                user_input[CONF_URL], user_input.get(CONF_API_KEY), errors
            )
            if data is not None:
                for other in self._async_current_entries():
                    if (
                        other.entry_id != entry.entry_id
                        and other.data.get(CONF_URL) == data[CONF_URL]
                    ):
                        return self.async_abort(reason="already_configured")
                # A name made from the old address follows the server to its
                # new one. Any other name, the user's own included, is kept.
                title = entry.title
                if title == _host_title(entry.data[CONF_URL]):
                    title = _host_title(data[CONF_URL])
                return self.async_update_reload_and_abort(entry, title=title, data=data)

        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(
                STEP_USER_SCHEMA,
                {CONF_URL: (user_input or entry.data).get(CONF_URL, "")},
            ),
            errors=errors,
        )


class SoundOptionsFlow(OptionsFlow):
    """Options of a SOUND server."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Choose the quality of what is sent to a speaker, and which speakers to offer."""
        if user_input is not None:
            # A list emptied in the form comes back missing. Store it empty,
            # so the player offers every speaker again.
            return self.async_create_entry(data={CONF_SPEAKERS: [], **user_input})

        return self.async_show_form(
            step_id="init",
            data_schema=self.add_suggested_values_to_schema(
                probatio.Schema(
                    {
                        probatio.Required(CONF_QUALITY, default=DEFAULT_QUALITY): SelectSelector(
                            SelectSelectorConfig(
                                options=list(QUALITIES),
                                translation_key=CONF_QUALITY,
                            )
                        ),
                        probatio.Optional(CONF_SPEAKERS): EntitySelector(
                            EntitySelectorConfig(domain="media_player", multiple=True)
                        ),
                    }
                ),
                self.config_entry.options,
            ),
        )
