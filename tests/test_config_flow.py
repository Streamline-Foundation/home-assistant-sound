"""Tests for the config flow."""

from homeassistant.config_entries import SOURCE_USER, ConfigEntryState
from homeassistant.const import CONF_API_KEY, CONF_URL
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
import pytest

from custom_components.streamline_sound.const import (
    CONF_KEY_SCOPE,
    CONF_QUALITY,
    CONF_SPEAKERS,
    DOMAIN,
    SCOPE_LIMITED,
    SCOPE_NONE,
    SCOPE_OWNER,
)

from .conftest import BASE_URL, LIMITED_KEY, OWNER_KEY, SoundServer, load, make_entry


async def _start(hass: HomeAssistant) -> str:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    assert result["errors"] == {}
    return result["flow_id"]


async def test_user_flow_without_a_key(hass: HomeAssistant, sound: SoundServer) -> None:
    """An address alone is enough, and no keyed route is asked."""
    flow_id = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        flow_id, {CONF_URL: "sound.test:51823/"}
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    # The first server is plain "SOUND": entity ids are made from the name and
    # should not carry an address.
    assert result["title"] == "SOUND"
    assert result["data"] == {CONF_URL: BASE_URL, CONF_KEY_SCOPE: SCOPE_NONE}
    assert result["result"].state is ConfigEntryState.LOADED
    assert {url.raw_path for url, _ in sound.calls()} == {"/health", "/api/library/generation"}
    assert all("x-api-key" not in headers for _, headers in sound.calls())


@pytest.mark.parametrize(("key", "scope"), [(OWNER_KEY, SCOPE_OWNER), (LIMITED_KEY, SCOPE_LIMITED)])
async def test_user_flow_with_a_key(
    hass: HomeAssistant, sound: SoundServer, key: str, scope: str
) -> None:
    """A key is checked, and what it may do is remembered."""
    flow_id = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        flow_id, {CONF_URL: BASE_URL, CONF_API_KEY: f"  {key} "}
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {CONF_URL: BASE_URL, CONF_KEY_SCOPE: scope, CONF_API_KEY: key}


@pytest.mark.parametrize(
    ("user_input", "break_server", "error"),
    [
        ({CONF_URL: "ftp://sound.test"}, None, "invalid_url"),
        ({CONF_URL: BASE_URL}, "down", "cannot_connect"),
        ({CONF_URL: BASE_URL}, "not_sound", "not_sound"),
        ({CONF_URL: BASE_URL, CONF_API_KEY: "wrong-wrong-wrong"}, None, "invalid_auth"),
    ],
)
async def test_user_flow_errors_and_recovery(
    hass: HomeAssistant,
    sound: SoundServer,
    user_input: dict[str, str],
    break_server: str | None,
    error: str,
) -> None:
    """Each refusal shows its own error, and a corrected form goes through."""
    health = sound.routes["/health"]
    if break_server == "down":
        sound.down = True
    elif break_server == "not_sound":
        sound.route("/health", "open", {"status": "ok"})

    flow_id = await _start(hass)
    result = await hass.config_entries.flow.async_configure(flow_id, user_input)
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": error}

    sound.down = False
    sound.routes["/health"] = health
    result = await hass.config_entries.flow.async_configure(
        flow_id, {CONF_URL: BASE_URL, CONF_API_KEY: OWNER_KEY}
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_unexpected_error_is_shown_not_raised(
    hass: HomeAssistant, sound: SoundServer
) -> None:
    """A bug in the check ends as an error on the form."""
    sound.route("/health", "open", RuntimeError("boom"))
    flow_id = await _start(hass)
    result = await hass.config_entries.flow.async_configure(flow_id, {CONF_URL: BASE_URL})
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "unknown"}


async def test_a_second_server_is_named_after_its_host(
    hass: HomeAssistant, sound: SoundServer
) -> None:
    """Only a second server gets its host in the name, to tell the two apart."""
    make_entry(SCOPE_NONE, title="SOUND").add_to_hass(hass)
    sound.mocker.get("http://cabin.test:51823/health", json=load("health"))
    sound.mocker.get("http://cabin.test:51823/api/library/generation", json=load("generation"))
    flow_id = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        flow_id, {CONF_URL: "http://cabin.test:51823"}
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "SOUND (cabin.test)"


async def test_the_same_server_is_not_added_twice(hass: HomeAssistant, sound: SoundServer) -> None:
    """A second entry for the same address is refused, however it is spelled."""
    make_entry(SCOPE_NONE).add_to_hass(hass)
    flow_id = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        flow_id, {CONF_URL: "HTTP://SOUND.test:51823/"}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_reauth(hass: HomeAssistant, sound: SoundServer) -> None:
    """After a refused key, a wrong key is refused and a right one is stored."""
    entry = make_entry(SCOPE_OWNER)
    entry.add_to_hass(hass)
    sound.owner_key = "newer-newer-newer"

    result = await entry.start_reauth_flow(hass)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reauth_confirm"
    assert result["description_placeholders"]["url"] == BASE_URL

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_API_KEY: OWNER_KEY}
    )
    assert result["errors"] == {"base": "invalid_auth"}

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_API_KEY: "newer-newer-newer"}
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert entry.data == {
        CONF_URL: BASE_URL,
        CONF_KEY_SCOPE: SCOPE_OWNER,
        CONF_API_KEY: "newer-newer-newer",
    }


async def test_reauth_with_a_limited_key_changes_the_scope(
    hass: HomeAssistant, sound: SoundServer
) -> None:
    """Replacing the owner key with a limited one is recorded as such."""
    entry = make_entry(SCOPE_OWNER)
    entry.add_to_hass(hass)
    result = await entry.start_reauth_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_API_KEY: LIMITED_KEY}
    )
    await hass.async_block_till_done()
    assert result["reason"] == "reauth_successful"
    assert entry.data[CONF_KEY_SCOPE] == SCOPE_LIMITED
    assert entry.data[CONF_API_KEY] == LIMITED_KEY


async def test_reconfigure_drops_the_key(hass: HomeAssistant, sound: SoundServer) -> None:
    """Leaving the key empty removes the stored one."""
    entry = make_entry(SCOPE_OWNER)
    entry.add_to_hass(hass)
    result = await entry.start_reconfigure_flow(hass)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reconfigure"

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_URL: BASE_URL})
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.data == {CONF_URL: BASE_URL, CONF_KEY_SCOPE: SCOPE_NONE}


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("SOUND", "SOUND"),
        ("Music in the cabin", "Music in the cabin"),
        ("SOUND (sound.test)", "SOUND (cabin.test)"),
    ],
)
async def test_reconfigure_keeps_the_name(
    hass: HomeAssistant, sound: SoundServer, title: str, expected: str
) -> None:
    """A new address changes the name only when the name was made from the old one."""
    entry = make_entry(SCOPE_NONE, title=title)
    entry.add_to_hass(hass)
    sound.mocker.get("http://cabin.test:51823/health", json=load("health"))
    sound.mocker.get("http://cabin.test:51823/api/library/generation", json=load("generation"))
    result = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_URL: "http://cabin.test:51823"}
    )
    await hass.async_block_till_done()
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_URL] == "http://cabin.test:51823"
    assert entry.title == expected


async def test_reconfigure_shows_errors(hass: HomeAssistant, sound: SoundServer) -> None:
    """A server that does not answer keeps the form open."""
    entry = make_entry(SCOPE_OWNER)
    entry.add_to_hass(hass)
    sound.down = True
    result = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_URL: BASE_URL})
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "cannot_connect"}
    assert entry.data[CONF_API_KEY] == OWNER_KEY


async def test_reconfigure_cannot_take_another_entrys_address(
    hass: HomeAssistant, sound: SoundServer
) -> None:
    """An entry cannot be pointed at a server another entry already has."""
    make_entry(SCOPE_NONE).add_to_hass(hass)
    other = make_entry(SCOPE_NONE)
    other.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        other, data={CONF_URL: "http://elsewhere.test:51823", CONF_KEY_SCOPE: SCOPE_NONE}
    )
    result = await other.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_URL: BASE_URL})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert other.data[CONF_URL] == "http://elsewhere.test:51823"


async def test_options_flow(hass: HomeAssistant, sound: SoundServer) -> None:
    """The quality sent to speakers can be chosen, and the speakers on offer."""
    entry = make_entry(SCOPE_OWNER)
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "init"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_QUALITY: "lossless"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options == {CONF_QUALITY: "lossless", CONF_SPEAKERS: []}

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {CONF_QUALITY: "lossless", CONF_SPEAKERS: ["media_player.kitchen"]},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options == {CONF_QUALITY: "lossless", CONF_SPEAKERS: ["media_player.kitchen"]}

    # Emptying the list in the form leaves the field out. That must clear it.
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_QUALITY: "lossless"}
    )
    assert entry.options == {CONF_QUALITY: "lossless", CONF_SPEAKERS: []}
