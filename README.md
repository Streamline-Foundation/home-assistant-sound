# Streamline SOUND for Home Assistant

A custom integration that connects Home Assistant to a
[SOUND](https://streamline.club) music server. It shows the state of the
server as sensors, and puts the server's library in the media browser so a
track can be played on any speaker Home Assistant controls.

> **Status: not yet tried on a real system.** Every test in this repository
> runs against a mocked SOUND server written from SOUND's route code. The
> integration has not been loaded into a running Home Assistant, has not
> talked to a running SOUND server, and nothing has been played on a real
> speaker. See [What has not been tried](#what-has-not-been-tried).

## What you get

### Sensors

| Entity | What it shows | Needs |
|---|---|---|
| Connection | Whether the server answers | nothing |
| Health | On when SOUND reports a problem with itself; the problems are listed in an attribute | nothing |
| Tracks | Number of tracks | nothing |
| Last scan | When the last library scan finished | nothing |
| Version | SOUND's version | nothing (see below) |
| Last restart | When the server last started | nothing |
| DLNA | Whether SOUND's DLNA server is reachable (off by default) | nothing |
| Albums, Artists | Library counts | any key |
| Library size, Total playing time | Size on disk and total length | any key |
| Library scan | Whether a scan is running | the owner key |

SOUND gives its version only to a caller on its own network, or to one that
presents the owner key. If Home Assistant reaches SOUND through a tunnel or a
proxy without the owner key, Version stays unknown.

### Media browser

With a key, **SOUND** appears under **Media**. Browse by artist, by album or
by what was added recently, pick a speaker, and play a track.

A track can also be played from an automation. Copy its `media_content_id`
from the media browser:

```yaml
action: media_player.play_media
target:
  entity_id: media_player.kitchen
data:
  media_content_type: music
  media_content_id: media-source://streamline_sound/<entry id>/track/<track id>
```

## Requirements

- Home Assistant 2026.12 or newer.
- A SOUND server, version 1.4.67 or newer, that this Home Assistant can reach
  over HTTP. The speakers must be able to reach it too, at the same address.

## Install

### From the Marketplace (once this repository is public)

[![Open your Home Assistant instance and open a repository in the Marketplace.](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=Streamline-Foundation&repository=home-assistant-sound&category=integration)

Open the link, add the repository, and install **Streamline SOUND**.

### By hand

1. Copy the `custom_components/streamline_sound/` folder of this repository
   into `custom_components/` in your Home Assistant configuration folder (the
   folder that holds `configuration.yaml`). Create `custom_components/` if it
   is not there.
2. Restart Home Assistant.

## Set up

1. Go to **Settings > Devices & services > Add integration** and choose
   **Streamline SOUND**.
2. Enter the address of your server as Home Assistant reaches it, for example
   `http://192.168.1.50:51823`.
3. Optionally enter a SOUND key. Leave it empty to get the status sensors
   only.

To change the address or the key later, open the integration and choose
**Reconfigure**. To choose what a speaker is sent (MP3 at up to 320 kbps, the
original file when it is lossless, or MP3 at 128 kbps), choose **Configure**.

## Keys and what leaves your server

**Which key to use.** SOUND's owner key gives full control of the server:
settings, scans, deletions. Home Assistant stores an integration's settings
on its own disk and in its backups, so a copy of that key lives wherever
those go. This integration only ever reads, and works with a limited key
too. SOUND 1.4.67 hands out a limited key only to an invited family member;
a key made for an integration is planned. Until then, decide whether you
want the owner key in Home Assistant, or the sensors without a key.

**What a speaker is given.** When you play a track, Home Assistant asks SOUND
for a play address and passes it to the speaker. That address:

- carries a token that is good for that one track for two hours, and never
  your key. SOUND also offers an address built around the key; the
  integration refuses to hand that one out, and tests pin it;
- is plain HTTP on your network unless your server address is HTTPS, so
  anyone who can watch your network, and the speaker and its maker's cloud if
  it reports what it plays, can fetch that track until the token expires;
- names the track by SOUND's id for it.

**What Home Assistant keeps.** The address of the track that is playing
shows as an attribute of the speaker, and Home Assistant's history may
record it. Identifiers in the media browser hold the track's path on the
server, because SOUND's library listings do not carry its stable track id
yet.

## What it asks of your server

Once a minute it reads `/health` and SOUND's scan counter, and with the owner
key whether a scan is running. SOUND answers all three from memory. The
library counts are read only when the scan counter moves, at most every six
hours otherwise, never while SOUND reports that it is still warming up, and
after a failed read not again for ten minutes. The library itself is read
only when someone opens it in the media browser.

## Limits

- **One track at a time.** A Home Assistant media source plays one item per
  request. There is no album play, queue, shuffle or gapless playback.
- **No search** yet.
- **Long pauses.** A speaker that asks for the audio again more than two
  hours after the track was started is refused.
- **Paths with a percent sign.** A track whose file path contains `%` cannot
  be played until SOUND's library listings carry its track id.
- **Covers** are loaded straight from the server, so they do not show in the
  Home Assistant app when you are away from home.
- **Large libraries** are listed 200 artists or albums to a page.

## What has not been tried

- Loading the integration in a running Home Assistant. It loads in Home
  Assistant's test harness (2026.12.3).
- Talking to a running SOUND server. The mocked server follows SOUND's route
  code at version 1.4.67.
- Playing on any real speaker. A lossless file sent at "High" quality is
  converted to MP3 as it plays the first time; whether Cast, Sonos, AirPlay
  or other speakers accept that stream is unknown.
- `hassfest` and the HACS validation. Their workflows are in
  `.github/workflows/` and run on GitHub.

## Development

```bash
uv venv --python 3.14 .venv
uv pip install --python .venv/bin/python -r requirements_test.txt
.venv/bin/python -m pytest
```

The tests use `pytest-homeassistant`, the test package Home Assistant
publishes. Its version number is the Home Assistant version the tests run
against. The `bluetooth` extra is needed even though this integration does
not use Bluetooth: the package's own fixtures patch a Bluetooth library, and
without the extra a newer, incompatible version of it is installed.

`tests/fixtures/README.md` says which SOUND route each fixture was written
from.
