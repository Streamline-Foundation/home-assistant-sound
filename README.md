# Streamline SOUND for Home Assistant

A custom integration that connects Home Assistant to a
[SOUND](https://streamline.club) music server. It shows the state of the
server as sensors, and puts the server's library in the media browser so a
track can be played on any speaker Home Assistant controls.

> **Status: the sensors have had one trial on a real system; the media
> browser has had none.** On 2026-12-23 the integration was installed in one
> Home Assistant (Core 2026.12.2), by hand and then from the Marketplace, and
> set up with no key against one SOUND server (1.4.68). Nothing has been
> browsed with a key, and nothing has been played on a real speaker. See
> [What has been tried](#what-has-been-tried) and
> [What has not been tried](#what-has-not-been-tried).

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

**SOUND** appears under **Media**. With a key, browse by artist, by album or
by what was added recently, pick a speaker, and play a track. Without a key
it says that browsing needs one.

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

### From the Marketplace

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

The first server is named **SOUND**, so its entities get ids such as
`sensor.sound_tracks`. A second server gets its host in the name, to tell the
two apart. Rename either one freely; a name you chose is kept.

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

## What has been tried

One trial, on 2026-12-23: Home Assistant OS 18.4 with Core 2026.12.2, and a
SOUND server at version 1.4.68 on the same network.

- Installed by hand (the folder copied into `custom_components/`, then a
  restart). Home Assistant listed **Streamline SOUND** with its icon, and its
  log had no entry from the integration.
- Set up with the server's address and no key. Seven entities were created:
  Connection, Health, Tracks, Last scan, Last restart and Version had values,
  and DLNA was there but disabled, as intended.
- **SOUND** appeared under **Media**. With no key it opened to an empty
  folder with no explanation. It now says that browsing needs a key and where
  to add one; that message was seen after the Marketplace install below.
- The Marketplace refused the repository while it was private ("GitHub
  answered with an error: Not Found"). Once it was public, **Add from link**
  accepted it, and **Install** put the newest commit over the copy installed
  by hand. After a restart the server set up earlier was still there, with
  the same values and nothing from the integration in the log.

## What has not been tried

- Installing a release from the Marketplace. There is no release yet, so the
  Marketplace installed the newest commit.
- Any key: the library counts, the scan sensor, and everything in the media
  browser. For those the tests still stand alone, against a mocked server
  that follows SOUND's route code at version 1.4.67.
- A server that goes down and comes back, a refused key, and a changed
  address, on a real system.
- Playing on any real speaker. A lossless file sent at "High" quality is
  converted to MP3 as it plays the first time; whether Cast, Sonos, AirPlay
  or other speakers accept that stream is unknown.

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

The icon is drawn in `assets/icon.svg`: SOUND's own speaker and waves, white
on a teal tile with transparent corners. After changing it, render both
sizes:

```sh
rsvg-convert -w 256 -h 256 assets/icon.svg -o custom_components/streamline_sound/brand/icon.png
rsvg-convert -w 512 -h 512 assets/icon.svg -o "custom_components/streamline_sound/brand/icon@2x.png"
```

## Licence

MIT. See [LICENSE](LICENSE).
