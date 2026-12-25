// Tests for the SOUND player card. Run with: node --test tests/card/
//
// The card is loaded from the file Home Assistant serves, into a fake page
// (dom.mjs), and driven the way a dashboard drives it: `setConfig`, then a
// new `hass` object on every change in the house.

import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";

import { installPage, shownOption } from "./dom.mjs";

const page = installPage();
const file = new URL("../../custom_components/streamline_sound/www/streamline-sound-card.js", import.meta.url);
// Loaded as text so Node takes it as a module whatever the folder says.
const card = await import(`data:text/javascript;base64,${readFileSync(file).toString("base64")}`);
const { Library, describe, findPlayers, formatTime, nextRepeat, playData, positionAt } = card;

const PLAYER = "media_player.sound";
const ALBUM = {
  title: "#1 Record",
  media_content_id: "media-source://streamline_sound/e1/album/Big%20Star/%231%20Record",
  media_content_type: "music",
  can_play: true,
  can_expand: true,
};
const TRACK = {
  title: "1. Feel",
  media_content_id: "media-source://streamline_sound/e1/track/a",
  media_content_type: "music",
  can_play: true,
  can_expand: false,
  thumbnail: "/api/media_player_proxy/media_player.sound/browse_media/music/cover?media_image_id=aaaa1111",
};
const MENU = {
  title: "SOUND",
  can_play: false,
  can_expand: true,
  children: [{ title: "Albums", media_content_id: "media-source://streamline_sound/e1/albums/1", media_content_type: "music", can_play: false, can_expand: true }],
};
// Everything the player can do with a full speaker chosen.
const FEATURES = 1 | 4 | 8 | 16 | 32 | 32768 | 262144;

function playerState(state = "idle", attributes = {}) {
  return {
    entity_id: PLAYER,
    state,
    attributes: { supported_features: FEATURES, source_list: ["Kitchen", "Office"], queue_size: 0, ...attributes },
  };
}

/** A stand-in for the `hass` object: it records what the card asks of Home Assistant. */
function makeHass(stateObj, answers = {}) {
  const hass = {
    states: stateObj ? { [PLAYER]: stateObj } : {},
    entities: { [PLAYER]: { platform: "streamline_sound" }, "media_player.kitchen": { platform: "cast" } },
    services: [],
    messages: [],
    // Actions Home Assistant refuses, by name, as it does a speaker that
    // cannot be chosen or a volume that cannot be set.
    refused: new Set(),
    callService: (...call) => {
      hass.services.push(call);
      return hass.refused.has(call[1]) ? Promise.reject(new Error("refused")) : Promise.resolve();
    },
    callWS: (message) => {
      hass.messages.push(message);
      if (hass.messages.length > 200) {
        // A card that asks in a loop never lets a test finish. Stop the run.
        console.error("The card keeps asking Home Assistant for the library.");
        process.exit(1);
      }
      const answer = answers[message.media_content_id ?? ""] ?? MENU;
      return answer instanceof Error ? Promise.reject(answer) : Promise.resolve(answer);
    },
  };
  return hass;
}

/** Make a card on the fake page, as the dashboard does. */
function makeCard(hass, config = {}) {
  const Card = page.defined.get("streamline-sound-card");
  const element = new Card();
  element.setConfig({ entity: PLAYER, ...config });
  element.hass = hass;
  return element;
}

const settle = () => new Promise((resolve) => setImmediate(resolve));
const byKey = (element, key) => element.shadowRoot.all().find((node) => node.dataset.key === key);
const text = (element) => element.shadowRoot.all().find((node) => node.tagName === "HA-CARD").textContent;

// The picker.

test("the card registers itself for the card picker, with a visual editor", () => {
  const Card = page.defined.get("streamline-sound-card");
  assert.ok(Card);
  assert.deepEqual(
    window.customCards.map((entry) => [entry.type, entry.name, entry.preview]),
    [["streamline-sound-card", "SOUND player", true]],
  );
  const form = Card.getConfigForm();
  assert.deepEqual(
    form.schema.map((field) => field.name),
    ["entity", "name", "library"],
  );
  assert.deepEqual(form.schema[0].selector, {
    entity: { filter: { integration: "streamline_sound", domain: "media_player" } },
  });
  assert.equal(form.computeLabel({ name: "library" }), "Show the library");
  // Picking the SOUND player in the picker suggests this card, and no other entity does.
  const suggest = window.customCards[0].getEntitySuggestion;
  const hass = makeHass(playerState());
  assert.deepEqual(suggest(hass, PLAYER), { config: { type: "custom:streamline-sound-card", entity: PLAYER } });
  assert.equal(suggest(hass, "media_player.kitchen"), null);
});

test("a new card starts with the SOUND player of the house", () => {
  const Card = page.defined.get("streamline-sound-card");
  const hass = makeHass(playerState());
  assert.deepEqual(findPlayers(hass), [PLAYER]);
  assert.deepEqual(Card.getStubConfig(hass), { entity: PLAYER });
  assert.deepEqual(Card.getStubConfig({ entities: {} }), { entity: "" });
});

test("a configuration without a media player is refused", () => {
  const Card = page.defined.get("streamline-sound-card");
  assert.throws(() => new Card().setConfig({}), /Choose the SOUND player/);
  assert.throws(() => new Card().setConfig({ entity: "light.kitchen" }), /media player/);
});

// What the card asks of Home Assistant, and when.

test("the library is asked for once, and never again as the house changes", async () => {
  const stateObj = playerState();
  const hass = makeHass(stateObj);
  const element = makeCard(hass);
  await settle();
  // The top level: only the player is named, so Home Assistant answers it
  // without asking SOUND.
  assert.deepEqual(hass.messages, [{ type: "media_player/browse_media", entity_id: PLAYER }]);
  // A hundred changes elsewhere in the house, and a few of the player itself.
  for (let round = 0; round < 100; round += 1) {
    element.hass = { ...hass, states: { ...hass.states, "light.kitchen": { state: String(round) } } };
  }
  for (const state of ["playing", "paused", "playing"]) {
    element.hass = { ...hass, states: { [PLAYER]: playerState(state, { queue_size: 2, queue_position: 1 }) } };
  }
  await settle();
  assert.equal(hass.messages.length, 1);
  assert.equal(hass.services.length, 0);
});

test("a change elsewhere in the house draws nothing", async () => {
  const hass = makeHass(playerState());
  const element = makeCard(hass);
  await settle();
  const drawn = byKey(element, "toggle");
  element.hass = { ...hass, states: { ...hass.states, "light.kitchen": { state: "on" } } };
  assert.equal(byKey(element, "toggle"), drawn);
  element.hass = { ...hass, states: { [PLAYER]: playerState("playing") } };
  assert.notEqual(byKey(element, "toggle"), drawn);
});

test("a change elsewhere in the house costs one look at the player's state", async () => {
  // Home Assistant hands every card a new object many times a second. All
  // the card does with one that leaves the player as it was is look once.
  const stateObj = playerState("playing", { queue_size: 1, queue_position: 1 });
  const hass = makeHass(stateObj);
  const element = makeCard(hass);
  await settle();
  let looks = 0;
  const states = {
    get [PLAYER]() {
      looks += 1;
      return stateObj;
    },
  };
  for (let round = 0; round < 50; round += 1) element.hass = { ...hass, states };
  assert.equal(looks, 50);
});

test("the speaker menu is left alone while the speaker reports", async () => {
  // A polled speaker writes a new state every few seconds: its position,
  // its volume. A menu that is drawn again closes under the hand.
  const base = { queue_size: 2, queue_position: 1, source: "Kitchen", volume_level: 0.4, media_duration: 200 };
  const hass = makeHass(playerState("playing", { ...base, media_position: 10 }));
  const element = makeCard(hass);
  await settle();
  const menu = byKey(element, "speaker");
  const place = menu.parent.parent;
  const before = place.replaced;
  for (let round = 0; round < 20; round += 1) {
    const changed = { ...base, media_position: 10 + round * 10, volume_level: 0.4 + round / 100, media_title: `Track ${round}` };
    element.hass = { ...hass, states: { [PLAYER]: playerState(round % 2 ? "playing" : "paused", changed) } };
  }
  assert.equal(byKey(element, "speaker"), menu);
  assert.equal(place.replaced, before);
  assert.match(text(element), /Track 19/);
  // It is drawn again when the speakers themselves change.
  element.hass = { ...hass, states: { [PLAYER]: playerState("playing", { ...base, source_list: ["Kitchen"] }) } };
  assert.notEqual(byKey(element, "speaker"), menu);
});

test("a place is asked for when it is opened, and going back asks nothing", async () => {
  const albums = { title: "Albums", can_expand: true, children: [ALBUM] };
  const album = { ...ALBUM, children: [TRACK] };
  const hass = makeHass(playerState(), {
    "media-source://streamline_sound/e1/albums/1": albums,
    [ALBUM.media_content_id]: album,
  });
  const element = makeCard(hass);
  await settle();
  byKey(element, "open media-source://streamline_sound/e1/albums/1").fire("click");
  await settle();
  byKey(element, `open ${ALBUM.media_content_id}`).fire("click");
  await settle();
  assert.deepEqual(hass.messages.slice(1), [
    {
      type: "media_player/browse_media",
      entity_id: PLAYER,
      media_content_id: "media-source://streamline_sound/e1/albums/1",
      media_content_type: "music",
    },
    { type: "media_player/browse_media", entity_id: PLAYER, media_content_id: ALBUM.media_content_id, media_content_type: "music" },
  ]);
  assert.match(text(element), /1\. Feel/);
  byKey(element, "back").fire("click");
  byKey(element, "back").fire("click");
  assert.equal(hass.messages.length, 3);
  assert.match(text(element), /Albums/);
  assert.equal(byKey(element, "back"), undefined);
});

test("without a key the card says that browsing needs one", async () => {
  const refused = Object.assign(new Error("Browsing the library needs a key. Add one to your SOUND server."), {
    code: "browse_error",
  });
  const hass = makeHass(playerState(), { "": refused });
  const element = makeCard(hass);
  await settle();
  assert.match(text(element), /Browsing the library needs a key/);
  // It does not keep asking.
  element.hass = { ...hass, states: { [PLAYER]: playerState("idle", { volume_level: 0.2 }) } };
  await settle();
  assert.equal(hass.messages.length, 1);
});

test("a failed open at the top can be tried again", async () => {
  const answers = { "": new Error("SOUND could not be browsed: no answer in time") };
  const hass = makeHass(playerState(), answers);
  const element = makeCard(hass);
  await settle();
  assert.match(text(element), /no answer in time/);
  assert.equal(hass.messages.length, 1);
  // SOUND is back. Without a way to ask again the card would be stuck here.
  delete answers[""];
  byKey(element, "retry").fire("click");
  await settle();
  assert.deepEqual(hass.messages[1], { type: "media_player/browse_media", entity_id: PLAYER });
  assert.match(text(element), /Albums/);
  assert.doesNotMatch(text(element), /no answer in time/);
  assert.equal(byKey(element, "retry"), undefined);
});

test("a failed open further down leaves the list, the way back and another try", async () => {
  const albums = { title: "Albums", can_expand: true, children: [ALBUM] };
  const answers = {
    "media-source://streamline_sound/e1/albums/1": albums,
    [ALBUM.media_content_id]: new Error("SOUND could not be browsed: not found"),
  };
  const hass = makeHass(playerState(), answers);
  const element = makeCard(hass);
  await settle();
  byKey(element, "open media-source://streamline_sound/e1/albums/1").fire("click");
  await settle();
  byKey(element, `open ${ALBUM.media_content_id}`).fire("click");
  await settle();
  assert.match(text(element), /not found/);
  // Still on the list of albums, which can be used.
  assert.match(text(element), /Albums/);
  assert.ok(byKey(element, `open ${ALBUM.media_content_id}`));
  assert.ok(byKey(element, "back"));
  // Another try asks for the same album again.
  answers[ALBUM.media_content_id] = { ...ALBUM, children: [TRACK] };
  byKey(element, "retry").fire("click");
  await settle();
  assert.equal(hass.messages[hass.messages.length - 1].media_content_id, ALBUM.media_content_id);
  assert.match(text(element), /1\. Feel/);
  assert.doesNotMatch(text(element), /not found/);
  // And going back from a failed open clears the error.
  answers[TRACK.media_content_id] = new Error("nothing there");
  byKey(element, "back").fire("click");
  assert.doesNotMatch(text(element), /not found|nothing there/);
});

test("the library is asked for again when the player comes back", async () => {
  const hass = makeHass(playerState());
  const element = makeCard(hass);
  await settle();
  element.hass = { ...hass, states: { [PLAYER]: playerState("unavailable") } };
  assert.match(text(element), /not available/);
  element.hass = { ...hass, states: { [PLAYER]: playerState() } };
  await settle();
  assert.equal(hass.messages.length, 2);
});

test("the preview in the card editor asks nothing", async () => {
  const hass = makeHass(playerState());
  const Card = page.defined.get("streamline-sound-card");
  const element = new Card();
  element.preview = true;
  element.setConfig({ entity: PLAYER });
  element.hass = hass;
  await settle();
  assert.equal(hass.messages.length, 0);
  assert.match(text(element), /Browse artists, albums/);
});

test("the library can be left off the card", async () => {
  const hass = makeHass(playerState());
  const element = makeCard(hass, { library: false, name: "Music" });
  await settle();
  assert.equal(hass.messages.length, 0);
  assert.match(text(element), /^Music/);
  assert.equal(element.getCardSize(), 4);
});

// The controls.

test("the speaker is picked from the player's sources", async () => {
  const hass = makeHass(playerState());
  const element = makeCard(hass);
  const select = byKey(element, "speaker");
  assert.deepEqual(
    select.children.map((option) => [option.textContent, option.disabled]),
    [
      ["Pick a speaker", true],
      ["Kitchen", false],
      ["Office", false],
    ],
  );
  select.fire("change", { value: "Office" });
  assert.deepEqual(hass.services, [["media_player", "select_source", { source: "Office" }, { entity_id: PLAYER }]]);

  const chosen = makeCard(makeHass(playerState("idle", { source: "Office" })));
  assert.deepEqual(
    byKey(chosen, "speaker").children.map((option) => [option.textContent, option.selected]),
    [
      ["Kitchen", false],
      ["Office", true],
    ],
  );
});

test("the menu never shows a speaker that is not the chosen one", async () => {
  // The player names a speaker that is not on its list (left out under
  // Configure, or an older player): nothing may look chosen.
  const stray = makeCard(makeHass(playerState("idle", { source: "Attic" })));
  const shown = shownOption(byKey(stray, "speaker"));
  assert.equal(shown.textContent, "Pick a speaker");
  assert.equal(byKey(stray, "speaker").children.filter((option) => option.selected).length, 1);

  // One speaker on offer and none chosen: it can be picked, because it is
  // not already the option on show.
  const hass = makeHass(playerState("idle", { source_list: ["Kitchen"] }));
  const single = makeCard(hass);
  const menu = byKey(single, "speaker");
  assert.equal(shownOption(menu).textContent, "Pick a speaker");
  assert.equal(shownOption(menu).disabled, true);
  menu.fire("change", { value: "Kitchen" });
  assert.deepEqual(hass.services, [["media_player", "select_source", { source: "Kitchen" }, { entity_id: PLAYER }]]);

  // With no speaker at all the menu says so and cannot be opened.
  const none = byKey(makeCard(makeHass(playerState("idle", { source_list: [] }))), "speaker");
  assert.equal(shownOption(none).textContent, "No speaker found");
  assert.equal(none.disabled, true);
});

test("while a track is being got ready it can be called off", () => {
  const hass = makeHass(playerState("buffering", { queue_size: 2, queue_position: 1 }));
  const element = makeCard(hass);
  const button = byKey(element, "toggle");
  assert.equal(button.getAttribute("aria-label"), "Stop");
  assert.equal(button.disabled, false);
  button.fire("click");
  assert.deepEqual(hass.services.map(([, service]) => service), ["media_stop"]);
});

test("where a pause would stop the track the main button says Stop", () => {
  // The player offers Pause for a speaker that plays inside its call, so
  // that "pause the music" is not refused, and says that it stops there.
  const playing = { queue_size: 2, queue_position: 1, source: "Kitchen" };
  const hass = makeHass(playerState("playing", { ...playing, pause_stops: true }));
  const element = makeCard(hass);
  const button = byKey(element, "toggle");
  assert.equal(button.getAttribute("aria-label"), "Stop");
  button.fire("click");
  assert.deepEqual(hass.services.map(([, service]) => service), ["media_stop"]);
  // The main button is drawn again when only that changes.
  element.hass = { ...hass, states: { [PLAYER]: playerState("playing", { ...playing, pause_stops: false }) } };
  assert.equal(byKey(element, "toggle").getAttribute("aria-label"), "Pause");
  byKey(element, "toggle").fire("click");
  assert.equal(hass.services[1][1], "media_pause");
});

test("there is always a Stop", () => {
  // A speaker that only pauses keeps its track, and the player keeps the
  // speaker. Stop lets go of it, so it must be there whatever plays.
  const queued = { queue_size: 2, queue_position: 1, source: "Kitchen" };
  for (const state of ["playing", "paused", "idle"]) {
    const hass = makeHass(playerState(state, queued));
    const element = makeCard(hass);
    const stop = byKey(element, "stop");
    assert.equal(stop.getAttribute("aria-label"), "Stop");
    assert.equal(stop.disabled, false, state);
    stop.fire("click");
    assert.deepEqual(hass.services, [["media_player", "media_stop", {}, { entity_id: PLAYER }]], state);
  }
  // Also with nothing queued: Stop reaches a speaker the player lost track of.
  assert.equal(byKey(makeCard(makeHass(playerState())), "stop").disabled, false);
  // It is in its place, switched off, while the main button is Stop itself.
  for (const [state, extra] of [["buffering", {}], ["playing", { pause_stops: true }], ["playing", { supported_features: 16 | 32 }]]) {
    const element = makeCard(makeHass(playerState(state, { ...queued, ...extra })));
    assert.equal(byKey(element, "toggle").getAttribute("aria-label"), "Stop");
    assert.equal(byKey(element, "stop").disabled, true, state);
  }
  // It never moves: the same place in the row whatever the main button is.
  const places = ["playing", "paused", "buffering", "idle"].map((state) => {
    const row = byKey(makeCard(makeHass(playerState(state, queued))), "stop").parent;
    return row.children.map((node) => node.dataset.key).indexOf("stop");
  });
  assert.deepEqual(places, [3, 3, 3, 3]);
});

test("a choice that Home Assistant refuses does not stay on show", async () => {
  const state = playerState("playing", { queue_size: 1, queue_position: 1, source: "Kitchen", volume_level: 0.4 });
  const hass = makeHass(state);
  const element = makeCard(hass);
  await settle();
  // An action that goes through draws nothing: the player's new state will.
  const menu = byKey(element, "speaker");
  const slider = byKey(element, "volume");
  slider.fire("change", { value: "55" });
  await settle();
  assert.equal(byKey(element, "volume"), slider);
  assert.equal(byKey(element, "speaker"), menu);
  // A pick that is refused changes nothing in the player. The menu shows
  // the pick, as a browser does, until it is drawn from the player again.
  hass.refused.add("select_source");
  for (const option of menu.children) option.selected = option.value === "Office";
  menu.fire("change", { value: "Office" });
  assert.equal(shownOption(menu).textContent, "Office");
  await settle();
  assert.notEqual(byKey(element, "speaker"), menu);
  assert.equal(shownOption(byKey(element, "speaker")).textContent, "Kitchen");
  // The same for a volume that is refused.
  hass.refused.add("volume_set");
  const dragged = byKey(element, "volume");
  dragged.fire("change", { value: "90" });
  await settle();
  assert.notEqual(byKey(element, "volume"), dragged);
  assert.equal(byKey(element, "volume").value, "40");
});

test("the controls are left alone while the volume is being dragged", async () => {
  const base = { queue_size: 2, queue_position: 1, source: "Kitchen", volume_level: 0.4 };
  const hass = makeHass(playerState("playing", base));
  const element = makeCard(hass);
  await settle();
  const slider = byKey(element, "volume");
  // A finger is on the slider while the speaker reports a new volume and
  // the track is paused elsewhere. Drawing now would take the slider away.
  slider.active = true;
  const paused = { ...hass, states: { [PLAYER]: playerState("paused", { ...base, volume_level: 0.5, media_title: "Feel" }) } };
  element.hass = paused;
  assert.equal(byKey(element, "volume"), slider);
  assert.equal(byKey(element, "toggle").getAttribute("aria-label"), "Pause");
  // The rest of the card is not held back.
  assert.match(text(element), /Feel/);
  // Let go: the volume is sent, and what was held back is drawn.
  slider.active = false;
  page.later.length = 0;
  slider.fire("change", { value: "70" });
  assert.equal(hass.services[0][1], "volume_set");
  assert.equal(page.later.length, 1);
  page.later.pop()();
  assert.notEqual(byKey(element, "volume"), slider);
  assert.equal(byKey(element, "volume").value, "50");
  assert.equal(byKey(element, "toggle").getAttribute("aria-label"), "Play");
});

test("letting go of the volume where it was still draws what was held back", async () => {
  // No change, so the slider sends nothing. The finger coming off draws it.
  const base = { queue_size: 2, queue_position: 1, source: "Kitchen", volume_level: 0.4 };
  for (const end of ["pointerup", "pointercancel"]) {
    const hass = makeHass(playerState("playing", base));
    const element = makeCard(hass);
    await settle();
    const slider = byKey(element, "volume");
    page.later.length = 0;
    // A touch that held nothing back draws nothing.
    slider.fire(end);
    assert.equal(page.later.length, 0, end);
    slider.active = true;
    element.hass = { ...hass, states: { [PLAYER]: playerState("paused", base) } };
    assert.equal(byKey(element, "toggle").getAttribute("aria-label"), "Pause", end);
    slider.active = false;
    slider.fire(end);
    assert.equal(page.later.length, 1, end);
    page.later.pop()();
    assert.notEqual(byKey(element, "volume"), slider, end);
    assert.equal(byKey(element, "toggle").getAttribute("aria-label"), "Play", end);
    assert.equal(hass.services.length, 0, end);
    // Drawn, nothing is held back any more: a later touch draws nothing.
    byKey(element, "volume").fire(end);
    assert.equal(page.later.length, 0, end);
  }
});

test("a part that is drawn again gives the keyboard back", async () => {
  const queued = { queue_size: 2, queue_position: 1, source: "Kitchen" };
  const hass = makeHass(playerState("playing", queued));
  const element = makeCard(hass);
  await settle();
  const next = byKey(element, "next");
  next.focus();
  element.hass = { ...hass, states: { [PLAYER]: playerState("paused", queued) } };
  const again = byKey(element, "next");
  assert.notEqual(again, next);
  assert.equal(element.shadowRoot.activeElement, again);
  // A part that is not drawn again keeps its node, and so the keyboard.
  const menu = byKey(element, "speaker");
  menu.focus();
  element.hass = { ...hass, states: { [PLAYER]: playerState("playing", queued) } };
  assert.equal(element.shadowRoot.activeElement, menu);
});

test("the buttons call the player's actions", async () => {
  const playing = playerState("playing", {
    queue_size: 2,
    queue_position: 1,
    media_title: "Feel",
    media_artist: "Big Star",
    media_album_name: "#1 Record",
    volume_level: 0.4,
    is_volume_muted: false,
    shuffle: false,
    repeat: "off",
    source: "Kitchen",
  });
  const hass = makeHass(playing);
  const element = makeCard(hass);
  assert.match(text(element), /Feel/);
  assert.match(text(element), /Big Star · #1 Record/);
  assert.match(text(element), /Track 1 of 2/);
  byKey(element, "toggle").fire("click");
  byKey(element, "next").fire("click");
  byKey(element, "previous").fire("click");
  byKey(element, "shuffle").fire("click");
  byKey(element, "repeat").fire("click");
  byKey(element, "mute").fire("click");
  byKey(element, "volume").fire("change", { value: "70" });
  assert.deepEqual(
    hass.services.map(([domain, service, data, target]) => [domain, service, data, target.entity_id]),
    [
      ["media_player", "media_pause", {}, PLAYER],
      ["media_player", "media_next_track", {}, PLAYER],
      ["media_player", "media_previous_track", {}, PLAYER],
      ["media_player", "shuffle_set", { shuffle: true }, PLAYER],
      ["media_player", "repeat_set", { repeat: "all" }, PLAYER],
      ["media_player", "volume_mute", { is_volume_muted: true }, PLAYER],
      ["media_player", "volume_set", { volume_level: 0.7 }, PLAYER],
    ],
  );
  assert.equal(byKey(element, "toggle").getAttribute("aria-label"), "Pause");

  // Paused, the same button plays. With nothing queued it cannot.
  const paused = makeCard(makeHass(playerState("paused", { queue_size: 2, queue_position: 1 })));
  assert.equal(byKey(paused, "toggle").getAttribute("aria-label"), "Play");
  assert.equal(byKey(paused, "toggle").disabled, false);
  const empty = makeCard(makeHass(playerState()));
  assert.equal(byKey(empty, "toggle").disabled, true);
  assert.match(text(empty), /Nothing is playing/);
});

test("a speaker that cannot pause or set its volume gets no such control", () => {
  const hass = makeHass(playerState("playing", { supported_features: 16 | 32, queue_size: 1, queue_position: 1 }));
  const element = makeCard(hass);
  assert.equal(byKey(element, "toggle").getAttribute("aria-label"), "Stop");
  byKey(element, "toggle").fire("click");
  assert.equal(hass.services[0][1], "media_stop");
  for (const key of ["volume", "mute", "shuffle", "repeat"]) assert.equal(byKey(element, key), undefined);
});

test("every control has a name a screen reader can say", async () => {
  const hass = makeHass(playerState("playing", { queue_size: 1, queue_position: 1, volume_level: 0.4 }), {
    "": { ...ALBUM, children: [TRACK] },
  });
  const element = makeCard(hass);
  await settle();
  const controls = element.shadowRoot.all().filter((node) => ["BUTTON", "INPUT", "SELECT"].includes(node.tagName));
  assert.ok(controls.length >= 10);
  for (const control of controls) {
    const named = control.getAttribute("aria-label") || control.textContent.trim() || control.parent.textContent.trim();
    assert.ok(named, `${control.tagName} ${control.dataset.key}`);
    if (control.tagName === "BUTTON") assert.equal(control.type, "button");
  }
});

// Playing from the library.

test("a track picked on an album plays the album from that track", async () => {
  const hass = makeHass(playerState(), { "": { ...ALBUM, children: [TRACK] } });
  const element = makeCard(hass);
  await settle();
  byKey(element, `open ${TRACK.media_content_id}`).fire("click");
  byKey(element, `add ${TRACK.media_content_id}`).fire("click");
  byKey(element, "play-all").fire("click");
  byKey(element, "add-all").fire("click");
  assert.deepEqual(
    hass.services.map(([, service, data]) => [service, data]),
    [
      ["play_media", { media_content_id: ALBUM.media_content_id, media_content_type: "music", extra: { start: TRACK.media_content_id } }],
      ["play_media", { media_content_id: TRACK.media_content_id, media_content_type: "music", enqueue: "add" }],
      ["play_media", { media_content_id: ALBUM.media_content_id, media_content_type: "music" }],
      ["play_media", { media_content_id: ALBUM.media_content_id, media_content_type: "music", enqueue: "add" }],
    ],
  );
});

test("a track on a list that cannot be played whole is played by itself", () => {
  assert.deepEqual(playData(TRACK, { parent: { ...ALBUM, can_play: false } }), {
    media_content_id: TRACK.media_content_id,
    media_content_type: "music",
  });
  assert.deepEqual(playData(TRACK), { media_content_id: TRACK.media_content_id, media_content_type: "music" });
});

test("names from the library are shown as text, never as markup", async () => {
  const nasty = { ...TRACK, title: '<img src=x onerror="alert(1)">' };
  const hass = makeHass(playerState("playing", { media_title: "<b>bold</b>", queue_size: 1, queue_position: 1 }), {
    "": { ...ALBUM, children: [nasty] },
  });
  const element = makeCard(hass);
  await settle();
  assert.match(text(element), /<b>bold<\/b>/);
  assert.match(text(element), /<img src=x/);
  assert.equal(element.shadowRoot.all().filter((node) => node.tagName === "B").length, 0);
  // The only pictures are the covers the card made itself.
  for (const image of element.shadowRoot.all().filter((node) => node.tagName === "IMG")) {
    assert.match(image.src, /^\/api\/media_player_proxy\//);
  }
});

test("covers are loaded from Home Assistant", async () => {
  const hass = makeHass(
    playerState("playing", { entity_picture: "/api/media_player_proxy/media_player.sound?token=t&cache=c", queue_size: 1, queue_position: 1 }),
    { "": { ...ALBUM, children: [TRACK] } },
  );
  const element = makeCard(hass);
  await settle();
  const pictures = element.shadowRoot.all().filter((node) => node.tagName === "IMG");
  assert.deepEqual(
    pictures.map((image) => image.src),
    ["/api/media_player_proxy/media_player.sound?token=t&cache=c", TRACK.thumbnail],
  );
  // A cover in the list is fetched only when it is scrolled into view. A
  // browser may fetch as soon as it has the address, so "lazy" comes first.
  assert.equal(pictures[1].loadingAtSrc, "lazy");
});

// The one timer.

test("the card's only timer moves the progress bar and asks nothing", async (t) => {
  // A clock that stands still: 50 seconds after the position was reported.
  const since = "2026-12-23T12:00:00.000Z";
  t.mock.method(Date, "now", () => Date.parse(since) + 50_000);
  const before = page.timers.length;
  const playing = playerState("playing", {
    queue_size: 1,
    queue_position: 1,
    media_duration: 200,
    media_position: 50,
    media_position_updated_at: since,
  });
  const hass = makeHass(playing);
  const element = makeCard(hass);
  element.connectedCallback();
  await settle();
  assert.equal(page.timers.length, before + 1);
  const asked = hass.messages.length;
  const { callback, delay } = page.timers[page.timers.length - 1];
  assert.equal(delay, 1000);
  for (let second = 0; second < 300; second += 1) callback();
  assert.equal(hass.messages.length, asked);
  assert.equal(hass.services.length, 0);
  const bar = element.shadowRoot.all().find((node) => node.getAttribute("role") === "progressbar").children[0];
  assert.equal(bar.style.width, "50%");
  element.disconnectedCallback();
});

// The small parts.

test("the position follows the clock only while playing", () => {
  const since = "2026-12-23T12:00:00.000Z";
  const now = Date.parse(since) + 30_000;
  const attributes = { media_position: 10, media_position_updated_at: since, media_duration: 200 };
  assert.equal(positionAt({ state: "playing", attributes }, now), 40);
  assert.equal(positionAt({ state: "paused", attributes }, now), 10);
  assert.equal(positionAt({ state: "playing", attributes: { ...attributes, media_position: 190 } }, now), 200);
  assert.equal(positionAt({ state: "idle", attributes: {} }, now), null);
  assert.equal(formatTime(0), "0:00");
  assert.equal(formatTime(200.5), "3:20");
  assert.equal(formatTime(3725), "1:02:05");
  assert.equal(formatTime(NaN), "");
});

test("the state of the player is read into what the card shows", () => {
  assert.deepEqual(describe(undefined), { found: false });
  const view = describe(playerState("buffering", { supported_features: 4, queue_size: 3, queue_position: 2, repeat: "nonsense" }));
  assert.equal(view.busy, true);
  assert.equal(view.queue, "2 of 3");
  assert.equal(view.repeat, "off");
  assert.deepEqual(view.can, { pause: false, volume: true, mute: false, previous: false, next: false, shuffle: false, repeat: false });
  assert.equal(view.pauseStops, false);
  assert.equal(describe(playerState("playing", { pause_stops: true })).pauseStops, true);
  assert.deepEqual(["off", "all", "one"].map(nextRepeat), ["all", "one", "off"]);
});

test("an answer that comes after a newer question is dropped", async () => {
  const waiting = [];
  const library = new Library((message) => new Promise((resolve) => waiting.push({ message, resolve })), PLAYER);
  const first = library.open(null);
  const second = library.open(ALBUM);
  waiting[1].resolve({ ...ALBUM, children: [TRACK] });
  assert.equal(await second, true);
  waiting[0].resolve(MENU);
  assert.equal(await first, false);
  assert.equal(library.current.title, "#1 Record");
  assert.equal(library.loading, false);
});
