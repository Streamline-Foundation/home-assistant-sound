# Streamline SOUND for Home Assistant

A custom integration that connects Home Assistant to a
[SOUND](https://streamline.club) music server. It shows the state of the
server as sensors, puts the server's library in the media browser, and adds
a player with a dashboard card: pick a speaker of the house, play an album
on it, and control what is playing.

> **Status: tried on one real system, without a key. Nothing has been
> browsed with a key on a real server, and nothing has been played on a real
> speaker.** On 2026-12-23 the integration was installed in one Home
> Assistant, by hand and from the Marketplace, and set up with no key
> against one SOUND server (1.4.68): the sensors, the player with its list
> of speakers, and the card with its "needs a key" notice were seen there.
> An album playing through was seen only in a throwaway Home Assistant with
> a pretend SOUND server and pretend speakers. See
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

### The player

SOUND streams music; it does not play it. The integration adds a media
player, named after your server (**SOUND**, `media_player.sound`), that does
the playing on a speaker you choose:

- **Its sources are your speakers**: every media player in Home Assistant
  that can be told to play something. Choosing a source chooses the speaker.
  To offer only some, list them under **Configure**.
- **It keeps a queue.** Play an album, an artist or the recently added list,
  and it sends the speaker one track after the other. The queue lives in
  Home Assistant, so the music goes on with the dashboard closed.
- **Play, stop, next, previous, shuffle and repeat** are its own.
  **Pause, volume, mute and seek** are passed on to the speaker, and
  offered when the speaker has them.

It is an ordinary media player, so the built-in media cards, automations and
voice work with it too:

```yaml
action: media_player.play_media
target:
  entity_id: media_player.sound
data:
  media_content_type: music
  media_content_id: media-source://streamline_sound/<entry id>/album/<artist>/<album>
  # enqueue: add     to put it at the end of the queue instead
```

Copy a `media_content_id` from the media browser of the player. It plays
only what is in the SOUND library.

### The card

![The SOUND player card: a track playing, the speaker picker, and an album open in the library](assets/card.jpg)

The **SOUND player** card is a face on that player: the speaker picker, what
is playing with its cover, the controls, and the library to browse and play
from. A track picked on an album plays the album from that track; **+** adds
a track or an album to the end of the queue, and with nothing playing what
was added starts at once.

The large button plays and pauses. Where a pause would not hold the track
(see [Limits](#limits)) it says **Stop**, because that is what it does. A
smaller **Stop** is always beside the controls. It lets go of a speaker that
is only paused. And it reaches the speaker that last got a track even when
the card shows nothing playing, whatever that speaker plays by then: until
it has been told once, another speaker is picked, the queue has played to
its end, or Home Assistant restarts.

The card comes with the integration. There is nothing else to install and no
dashboard resource to add:

1. Open a dashboard, choose **Edit**, then **Add card**.
2. Under **By card**, search for **SOUND player**. Picking the SOUND player
   under **By entity** suggests it too.
3. The editor has three fields: the player, an optional heading, and whether
   the library is shown.

In YAML:

```yaml
type: custom:streamline-sound-card
entity: media_player.sound
name: Music        # optional
library: true      # optional, false leaves the library off
```

After an update of the integration, restart Home Assistant when the
Marketplace asks for it, then reload the page in your browser (in the app:
close and open it) to get the new card.

### Media browser

**SOUND** appears under **Media**. With a key, browse by artist, by album or
by what was added recently, pick a speaker, and play a track. Without a key
it says that browsing needs one, and so does the card.

From here a speaker plays one track at a time. To play an album, use the
player. A single track can also be sent to a speaker from an automation:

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

Open the link, add the repository, and install **Streamline SOUND**. An
update needs a restart of Home Assistant, and so does an install over a copy
that is already running; the Marketplace says so and offers the button.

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
original file when it is lossless, or MP3 at 128 kbps), and which media
players the player offers as speakers, choose **Configure**.

## Keys and what leaves your server

**Which key to use.** SOUND's owner key gives full control of the server:
settings, scans, deletions. Home Assistant stores an integration's settings
on its own disk and in its backups, so a copy of that key lives wherever
those go. This integration only ever reads, and works with a limited key
too. SOUND 1.4.67 hands out a limited key only to an invited family member;
a key made for an integration is planned. Until then, decide whether you
want the owner key in Home Assistant, or the sensors without a key.

**Where the owner key is.** Not on SOUND's settings page: the box that shows
it is on a tab that release builds hide (read in SOUND's code at 1.4.67).
It is wherever you kept it when the server was set up. The key planned for
integrations is made, and shown once, on the settings page itself.

**What a speaker is given.** When you play a track, Home Assistant asks SOUND
for a play address and passes it to the speaker. The player works the same
way, track by track: it hands the speaker the track as the media browser
names it, and the speaker's own integration asks for the address. That
address:

- carries a token that is good for that one track for two hours, and never
  your key. SOUND also offers an address built around the key; the
  integration refuses to hand that one out, and tests pin it;
- is plain HTTP on your network unless your server address is HTTPS, so
  anyone who can watch your network, and the speaker and its maker's cloud if
  it reports what it plays, can fetch that track until the token expires;
- names the track by SOUND's id for it.

**What Home Assistant keeps.** The address of the track that is playing
shows as an attribute of the speaker, and Home Assistant's history may
record it. The player itself shows the track as the media browser names it,
with no token. Identifiers in the media browser hold the track's path on the
server, because SOUND's library listings do not carry its stable track id
yet.

**What the card can reach.** Only Home Assistant. The card is one file that
opens no connection of its own: it calls actions on the player and asks
Home Assistant for the library, over the connection the dashboard already
has. It never asks for the key or for a play address, and reads neither.
The key is not anywhere in the browser. Like every card, it is handed the
states of the whole house, and the state of a speaker that is playing holds
the address it plays (see above); the card does not look at it. The covers
it shows, and the covers in the player's media browser, are fetched by Home
Assistant, so they also show in the app away from home. (The covers under
**Media** are still loaded straight from the server.)

## What it asks of your server

Once a minute it reads `/health` and SOUND's scan counter, and with the owner
key whether a scan is running. SOUND answers all three from memory. The
library counts are read only when the scan counter moves, at most every six
hours otherwise, never while SOUND reports that it is still warming up, and
after a failed read not again for ten minutes. The library itself is read
only when someone opens it, in the media browser or on the card.

The player and the card add nothing on a timer. Playing an album costs one
request for its tracks, then one for each track as its turn comes, made by
the speaker's integration to get the play address. The first look at the
card's library costs SOUND nothing: Home Assistant answers the top level by
itself. The card does not search, and nothing here opens SOUND's player
socket.

Covers are extra requests: one for each cover the card shows, up to 200 on a
page of albums, fetched from SOUND by Home Assistant as the list is scrolled
into view, and one for the cover of each track as it starts. SOUND serves
covers without a key.

## Limits

- **A short silence between tracks.** The player sends the next track when
  the speaker reports that the current one is over. There is no gapless
  playback, and no crossfade.
- **The next track depends on the speaker's reports.** A track counts as
  over when the speaker has reported playing for about its whole length and
  then stops. A speaker that reports nothing, or reports late, may stop the
  queue after a track; **Next** carries on. A track stopped on the speaker
  itself, or one the speaker never starts, ends the queue on purpose: a
  speaker that cannot play the stream is not sent the rest of the album.
- **Speakers that play inside the request.** Some integrations do not hand
  the address to the device: they fetch the audio themselves, stream it to
  the device, and answer only when the track is over. Home Assistant's
  Apple TV integration does (read in its code, not tried). For those, the
  end of that request counts as the end of the track, and the track that is
  playing is stopped before another is sent, so skipping takes a moment.
- **An album started on such a speaker while it plays something else.**
  The player cannot tell the speaker's first reports from the music
  before, and counts them only when the speaker is still inside the
  request, and playing, 40 seconds after the track was sent. A track
  shorter than that is over by then and counts for little or nothing:
  after one of about 20 seconds or more the next track comes about half a
  minute late; after a shorter one, or if the speaker shows "paused" after
  the track, the queue stops until you press Next.
- **A pause stops the track on those speakers.** A pause there ends the
  request, and with it the track. The player still offers Pause when the
  speaker has one: Home Assistant refuses a pause that is not on offer,
  and "pause the music" from a voice assistant or an automation must not
  leave the speaker playing. The pause stops the track and keeps the
  place; Play starts the track again from its beginning. The card shows
  Stop there instead of Pause, and the player's `pause_stops` attribute is
  on. On any other speaker the same holds only until the speaker has taken
  the track, which for most is the moment its play request returns. A
  speaker that answers at once and loads the track afterwards (the Roku
  kind) is passed a pause in that time like any other, as its play/pause
  key. A pause pressed on the speaker itself in a track's last seconds is
  taken for its end.
- **Speakers with no Stop.** Some speakers can only be paused, and their
  pause is the play/pause key of a remote: pressed at the wrong moment it
  starts the music instead. Home Assistant's Roku integration works that
  way (read in its code, not tried). Stop pauses such a speaker only when
  its last report says playing. A track that is still loading there cannot
  be called off: the player lets go, asks the speaker what it is doing,
  and for 15 seconds pauses it when it reports playing, and not a second
  time unless it has reported something else in between. If the report
  comes later than that, the track plays; pause it on the speaker. Stop
  leaves such a speaker paused on the track, not idle. The last report can
  be half a second old: a Pause through the player and a Stop right after
  it, as a script might send them, press the key twice.
- **A Stop that comes before the track was heard.** On any speaker, when
  Stop comes before the speaker has reported playing the track, the track
  may still start. For 15 seconds the speaker is stopped when it reports
  playing, wherever that music comes from: something else started on it in
  that time is stopped too.
- **Somebody else on the speaker.** When something else starts playing on
  the chosen speaker, the player lets go of it. It can tell only when the
  speaker names what it plays. With a speaker that does not (Roku and Apple
  TV do not), the player goes on believing its track is playing, and may
  send its next track when the other programme ends. Press Stop on the
  card before using the speaker for something else.
- **A speaker left out under Configure while it plays** finishes its track,
  and the queue stops there. The music never moves to another speaker by
  itself. Next is refused, and so is Play once the track is over, until a
  speaker is picked; Stop still reaches the speaker that was playing.
- **A restart of Home Assistant forgets the queue.** An ordinary speaker
  goes on with the track it has, and stops after it. A speaker that plays
  inside the request stops at once, also when the SOUND server's entry is
  reloaded, as it is when you change its key. The chosen speaker is
  remembered.
- **Commands are taken one at a time.** Pressed quickly one after the
  other, the last one wins: of two speakers picked in a row the music goes
  to the second, and a Stop pressed while SOUND is still being asked for
  an album calls the album off. So does a speaker picked in that time,
  without a message. The queue going on to its next track by itself is no
  command: it does not call off an album that was asked for. Not called
  off by a Stop: **+** pressed while nothing plays. What was added starts
  when SOUND answers; press Stop again.
  Calling off a track that a speaker is still getting ready takes about
  five seconds, and up to twenty with a speaker that does not answer: no
  stop is waited for without end. A speaker that has not taken a stop by
  then is let go of all the same; if it plays on, stop it on the speaker.
- **Moving to another speaker starts the track again** from its beginning.
  With nothing playing, picking another speaker tells the old one nothing.
- **From the media browser, one track at a time.** Album play, the queue,
  shuffle and repeat are the player's.
- **No search** yet.
- **Long pauses.** A speaker that asks for the audio again more than two
  hours after the track was started is refused.
- **Paths with a percent sign.** A track whose file path contains `%` cannot
  be played until SOUND's library listings carry its track id.
- **Covers under Media** are loaded straight from the server, so they do not
  show there in the Home Assistant app when you are away from home. On the
  card and in the player's own browser they do.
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

A second trial the same day, of the player and the card, **not on a real
system**: a throwaway Home Assistant 2026.12.3 on a Mac, a pretend SOUND
server that answers with this repository's test fixtures and applies SOUND's
key rules, and two pretend speakers that fetch the address they are given
and then report playing for 25 seconds.

- The integration loaded with its new dependencies, and its log had no
  error. The player appeared as `media_player.sound`, with the two speakers
  as its sources.
- The frontend loaded the card from the integration's folder by itself.
  **Add card > By card** listed **SOUND player** with a live preview, and
  picking it opened the editor with its three fields.
- On the dashboard the card listed the library, with covers. Playing an
  album showed the first track, its cover and a moving position; when the
  pretend speaker reached the end, the second track started by itself; after
  it the player was idle at the top of the queue.
- The pretend speaker was handed the track as the media browser names it,
  and fetched an address with a token and no key; the pretend server
  accepted it. The server's log shows one request for the album's tracks and
  one for each track's address.
- After a restart of that Home Assistant the chosen speaker was still
  chosen, and the queue was empty.
- The speaker picker was set from a script, not by hand: its menu is drawn
  by the operating system and could not be operated in the test browser.

A third trial, late on 2026-12-23, **on the real system again, still with
no key**: the branch that adds the player and the card, copied by hand over
the Marketplace's copy, and one restart (Core 2026.12.3 by then).

- The integration loaded as version 0.2.0 with eight entities, the player
  being the eighth, and nothing from it in the log.
- The player was idle with an empty queue and no speaker chosen. Its sources
  were the eight media players of that house that can be told to play
  something (Apple TV, Roku, and a browser from another custom
  integration). The two that cannot were left out.
- The frontend loaded the card by itself. In **Add card > By entity**,
  picking the SOUND player showed the built-in tile and media control cards
  drawn for it, and suggested **SOUND player** among the community cards.
  The card went into a sections view.
- On the dashboard the card showed "Nothing is playing", the controls, "Pick
  a speaker", and in the library's place: "Browsing the library needs a key.
  Add one to your SOUND server under Settings > Devices & services >
  Streamline SOUND > Reconfigure".
- No key was entered, so nothing was browsed and nothing was played. The
  owner key could not be found on SOUND's settings page (see
  [Keys](#keys-and-what-leaves-your-server)).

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
- The player and the card with a key on a real Home Assistant: browsing a
  real SOUND server, and playing on a real speaker. Above all: whether a
  real speaker's reports let the next track start (see [Limits](#limits)),
  which differs from one kind of speaker to the next. How Cast, Sonos,
  DLNA, Apple TV and Roku take a track, and how Apple TV and Roku stop and
  pause, was read in Home Assistant's code at 2026.12.3, not seen. What a
  Roku does with its play/pause key while it loads a track is not known.
  The stand-in speakers of the tests follow what was read.
- Choosing a speaker on a real system, and its volume through the player.
- The card in the Home Assistant app on a phone, and with a screen reader.
- Using the built-in media cards on the player. They were seen drawn, not
  operated.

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
without the extra a newer, incompatible version of it is installed. The
frontend package is there because the integration has the frontend load its
card, so the frontend has to set up in the tests.

The card is `custom_components/streamline_sound/www/streamline-sound-card.js`:
one plain JavaScript module with no build step and nothing bundled. Home
Assistant serves the folder at `/streamline_sound/`, and the integration
adds the file to the pages of the frontend. Its tests run in Node (20 or
newer), with no packages to install, on a small stand-in for a page:

```bash
node --test tests/card/card.test.mjs
```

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
