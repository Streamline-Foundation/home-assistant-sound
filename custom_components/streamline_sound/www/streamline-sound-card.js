/**
 * SOUND player card for Home Assistant.
 *
 * A face on the "SOUND" media player of the Streamline SOUND integration:
 * pick the speaker, see and control what is playing, and browse the library.
 *
 * One plain module, no build step and nothing bundled. Three rules:
 *
 * - The card never talks to the SOUND server. Everything goes to Home
 *   Assistant over the connection the dashboard already has: actions on the
 *   player, and `media_player/browse_media` for the library. So no SOUND key
 *   and no stream address ever reaches this file.
 * - The library is asked for only when somebody opens a place in it. The
 *   first look at the top level costs SOUND nothing: Home Assistant answers
 *   it by itself.
 * - The one timer here moves the progress bar. It asks nobody anything.
 */

export const DOMAIN = "streamline_sound";
export const CARD_TYPE = "streamline-sound-card";

// Bits of a media player's `supported_features`.
export const FEATURE = {
  PAUSE: 1,
  VOLUME_SET: 4,
  VOLUME_MUTE: 8,
  PREVIOUS_TRACK: 16,
  NEXT_TRACK: 32,
  SHUFFLE_SET: 32768,
  REPEAT_SET: 262144,
};

const REPEAT_ORDER = ["off", "all", "one"];
const REPEAT_LABEL = { off: "Repeat is off", all: "Repeating the queue", one: "Repeating this track" };

// ---------------------------------------------------------------------------
// Logic. Nothing below this line up to the element touches the page, so the
// tests run it without a browser.
// ---------------------------------------------------------------------------

/** Return the entity ids of the SOUND players, in the order Home Assistant lists them. */
export function findPlayers(hass) {
  return Object.keys(hass?.entities ?? {}).filter(
    (id) => id.startsWith("media_player.") && hass.entities[id].platform === DOMAIN,
  );
}

/** Return how far into the track the player is, in seconds, at `now` (milliseconds). */
export function positionAt(stateObj, now) {
  const attributes = stateObj?.attributes ?? {};
  const position = Number(attributes.media_position);
  if (!Number.isFinite(position)) return null;
  let seconds = position;
  const since = Date.parse(attributes.media_position_updated_at ?? "");
  if (stateObj.state === "playing" && Number.isFinite(since)) {
    seconds += Math.max(0, (now - since) / 1000);
  }
  const duration = Number(attributes.media_duration);
  return Number.isFinite(duration) && duration > 0 ? Math.min(seconds, duration) : seconds;
}

/** Write seconds as m:ss, or h:mm:ss for an hour and more. */
export function formatTime(seconds) {
  if (!Number.isFinite(seconds) || seconds < 0) return "";
  const whole = Math.floor(seconds);
  const s = String(whole % 60).padStart(2, "0");
  const m = Math.floor(whole / 60) % 60;
  const h = Math.floor(whole / 3600);
  return h ? `${h}:${String(m).padStart(2, "0")}:${s}` : `${m}:${s}`;
}

/** Turn the player's state into what the card shows. Plain data, no page. */
export function describe(stateObj) {
  if (!stateObj) return { found: false };
  const attributes = stateObj.attributes ?? {};
  const features = Number(attributes.supported_features) || 0;
  const can = (bit) => (features & bit) !== 0;
  const size = Number(attributes.queue_size) || 0;
  const place = Number(attributes.queue_position) || 0;
  const repeat = REPEAT_ORDER.includes(attributes.repeat) ? attributes.repeat : "off";
  const volume = Number(attributes.volume_level);
  return {
    found: true,
    available: stateObj.state !== "unavailable",
    state: stateObj.state,
    playing: stateObj.state === "playing",
    busy: stateObj.state === "buffering",
    title: attributes.media_title ?? "",
    byline: [attributes.media_artist, attributes.media_album_name].filter(Boolean).join(" · "),
    picture: attributes.entity_picture ?? "",
    queue: size > 0 && place > 0 ? `${place} of ${size}` : "",
    hasQueue: size > 0,
    speakers: Array.isArray(attributes.source_list) ? attributes.source_list : [],
    speaker: attributes.source ?? "",
    volume: Number.isFinite(volume) ? volume : null,
    muted: attributes.is_volume_muted === true,
    duration: Number(attributes.media_duration) || 0,
    shuffle: attributes.shuffle === true,
    repeat,
    // On some speakers a pause can only stop the track, and so it does
    // while a track is still on its way. The player says when.
    pauseStops: attributes.pause_stops === true,
    can: {
      pause: can(FEATURE.PAUSE),
      volume: can(FEATURE.VOLUME_SET),
      mute: can(FEATURE.VOLUME_MUTE),
      previous: can(FEATURE.PREVIOUS_TRACK),
      next: can(FEATURE.NEXT_TRACK),
      shuffle: can(FEATURE.SHUFFLE_SET),
      repeat: can(FEATURE.REPEAT_SET),
    },
  };
}

/** Return the repeat mode that comes after this one. */
export function nextRepeat(mode) {
  return REPEAT_ORDER[(REPEAT_ORDER.indexOf(mode) + 1) % REPEAT_ORDER.length];
}

/**
 * Return the data of the `media_player.play_media` action for an item of the
 * library.
 *
 * A track picked from an album or a list that can be played whole starts
 * that album or list at the track, so the music goes on after it. `enqueue`
 * ("add") puts the item at the end of the queue instead.
 */
export function playData(item, { parent = null, enqueue = null } = {}) {
  const data = {
    media_content_id: item.media_content_id,
    media_content_type: item.media_content_type,
  };
  if (enqueue) {
    data.enqueue = enqueue;
  } else if (parent?.can_play && !item.can_expand) {
    data.media_content_id = parent.media_content_id;
    data.media_content_type = parent.media_content_type;
    data.extra = { start: item.media_content_id };
  }
  return data;
}

/**
 * Where the reader is in the library.
 *
 * `send` passes one message to Home Assistant and returns a promise of the
 * answer. It is called once for every place the reader opens, and never
 * otherwise: going back shows the answer already held.
 */
export class Library {
  constructor(send, entityId) {
    this._send = send;
    this.entityId = entityId;
    this.path = [];
    this.loading = false;
    this.error = "";
    // The place whose opening failed (null for the top level), for `retry`.
    this.failed = null;
    this._asked = 0;
  }

  /** The place being shown, with its children, or null before the first answer. */
  get current() {
    return this.path.length ? this.path[this.path.length - 1] : null;
  }

  get canGoBack() {
    return this.path.length > 1;
  }

  /** Open the top level (no item) or a place in the library. */
  async open(item = null) {
    const asked = ++this._asked;
    const message = { type: "media_player/browse_media", entity_id: this.entityId };
    if (item) {
      message.media_content_id = item.media_content_id;
      message.media_content_type = item.media_content_type;
    }
    this.loading = true;
    this.error = "";
    try {
      const answer = await this._send(message);
      if (asked !== this._asked) return false;
      if (!answer) throw new Error("");
      this.path = item ? [...this.path, answer] : [answer];
      this.failed = null;
    } catch (err) {
      if (asked !== this._asked) return false;
      // The place the reader was on stays as it is, so there is a way on.
      this.error = err?.message || "The library could not be opened.";
      this.failed = item;
    }
    this.loading = false;
    return true;
  }

  /** Ask again for the place whose opening failed. */
  retry() {
    return this.open(this.failed);
  }

  /** Go back one place. Nothing is asked. */
  back() {
    if (!this.canGoBack) return;
    this._asked += 1;
    this.path = this.path.slice(0, -1);
    this.loading = false;
    this.error = "";
    this.failed = null;
  }

  /** Forget everything, for when the player comes back after a change. */
  reset() {
    this._asked += 1;
    this.path = [];
    this.loading = false;
    this.error = "";
    this.failed = null;
  }
}

// ---------------------------------------------------------------------------
// The element.
// ---------------------------------------------------------------------------

const ICONS = {
  play: "M8 5v14l11-7z",
  pause: "M6 5h4v14H6zM14 5h4v14h-4z",
  stop: "M6 6h12v12H6z",
  next: "M6 6l8.5 6L6 18zM16 6h2v12h-2z",
  previous: "M18 6l-8.5 6L18 18zM6 6h2v12H6z",
  back: "M15.4 7.4L14 6l-6 6 6 6 1.4-1.4L10.8 12z",
  add: "M11 5h2v6h6v2h-6v6h-2v-6H5v-2h6z",
  volume: "M4 9v6h4l5 5V4L8 9zM15.5 8.5a4.5 4.5 0 010 7v-7z",
  muted: "M4 9v6h4l5 5V4L8 9zM15.3 9.3l1.4-1.4L19 10.2l2.3-2.3 1.4 1.4-2.3 2.3 2.3 2.3-1.4 1.4-2.3-2.3-2.3 2.3-1.4-1.4 2.3-2.3z",
  shuffle: "M4 7h3.6l7.2 10H18v2l3-3-3-3v2h-2.2L8.6 5H4zM18 7v2l3-3-3-3v2h-3.2l-2.3 3.2 1.2 1.7L15.8 7zM4 17h4.6l2.3-3.2-1.2-1.7L7.6 15H4z",
  repeat: "M7 7h10v3l4-4-4-4v3H5v6h2zM17 17H7v-3l-4 4 4 4v-3h12v-6h-2z",
  note: "M10 4v10.6A3.5 3.5 0 108 18V8h8V4z",
  folder: "M4 6h6l2 2h8v10H4z",
};

const STYLE = `
  :host { display: block; }
  [hidden] { display: none !important; }
  ha-card { padding: 16px; color: var(--primary-text-color); }
  .name { font-size: 1.1em; font-weight: 500; margin: 0 0 12px; }
  .notice { color: var(--secondary-text-color); margin: 4px 0; }
  .error { color: var(--error-color, #db4437); margin: 8px 0; }
  .now { display: flex; gap: 12px; align-items: center; min-height: 64px; }
  .cover { width: 64px; height: 64px; flex: none; border-radius: 8px; overflow: hidden;
    background: var(--secondary-background-color); color: var(--secondary-text-color);
    display: flex; align-items: center; justify-content: center; }
  .cover img { width: 100%; height: 100%; object-fit: cover; display: block; }
  .words { min-width: 0; flex: 1; }
  .title { font-weight: 500; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .byline, .queue { color: var(--secondary-text-color); font-size: 0.9em;
    overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .progress { display: flex; align-items: center; gap: 8px; margin-top: 12px;
    color: var(--secondary-text-color); font-size: 0.8em; font-variant-numeric: tabular-nums; }
  .bar { flex: 1; height: 4px; border-radius: 2px; background: var(--divider-color); overflow: hidden; }
  .bar div { height: 100%; width: 0; background: var(--primary-color); }
  .row { display: flex; align-items: center; gap: 4px; margin-top: 8px; flex-wrap: wrap; }
  .spacer { flex: 1; }
  button { font: inherit; color: inherit; background: none; border: 0; border-radius: 50%;
    width: 40px; height: 40px; padding: 8px; cursor: pointer; flex: none;
    display: inline-flex; align-items: center; justify-content: center; }
  button.main { width: 48px; height: 48px; background: var(--primary-color);
    color: var(--text-primary-color, #fff); }
  button.text { width: auto; height: 32px; padding: 0 12px; border-radius: 16px;
    border: 1px solid var(--divider-color); font-size: 0.9em; }
  button[aria-pressed="true"] { color: var(--primary-color); }
  button:hover:not(:disabled) { background: var(--secondary-background-color); }
  button.main:hover:not(:disabled) { background: var(--primary-color); opacity: 0.9; }
  button:disabled { opacity: 0.4; cursor: default; }
  button:focus-visible, select:focus-visible, input:focus-visible {
    outline: 2px solid var(--primary-color); outline-offset: 2px; }
  svg { width: 24px; height: 24px; fill: currentColor; display: block; }
  input[type="range"] { flex: 1; min-width: 80px; max-width: 200px; accent-color: var(--primary-color); }
  label.speaker { display: flex; align-items: center; gap: 8px; margin-top: 12px;
    color: var(--secondary-text-color); font-size: 0.9em; }
  select { flex: 1; min-width: 0; font: inherit; color: var(--primary-text-color);
    background: var(--card-background-color, transparent); border: 1px solid var(--divider-color);
    border-radius: 8px; padding: 8px; }
  .library { margin-top: 16px; border-top: 1px solid var(--divider-color); padding-top: 8px; }
  .where { display: flex; align-items: center; gap: 4px; min-height: 40px; }
  .where .place { flex: 1; min-width: 0; font-weight: 500; overflow: hidden;
    text-overflow: ellipsis; white-space: nowrap; }
  ul { list-style: none; margin: 4px 0 0; padding: 0; max-height: 320px; overflow-y: auto; }
  li { display: flex; align-items: center; gap: 4px; }
  li button.open { flex: 1; min-width: 0; width: auto; height: auto; min-height: 44px;
    border-radius: 8px; padding: 4px 8px; justify-content: flex-start; gap: 12px; text-align: left; }
  li img, li .thumb { width: 36px; height: 36px; flex: none; border-radius: 4px; object-fit: cover; }
  li .thumb { background: var(--secondary-background-color); color: var(--secondary-text-color);
    display: flex; align-items: center; justify-content: center; }
  li .thumb svg { width: 20px; height: 20px; }
  li .label { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
`;

/** Make an element. Text always goes in as text, never as markup. */
function h(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (value === null || value === undefined || value === false) continue;
    if (key === "class") node.className = value;
    else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else if (key in node && key !== "list") node[key] = value;
    else node.setAttribute(key, value === true ? "" : value);
  }
  for (const child of children.flat()) {
    if (child === null || child === undefined || child === false) continue;
    node.append(child);
  }
  return node;
}

function icon(name) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("aria-hidden", "true");
  const path = document.createElementNS("http://www.w3.org/2000/svg", "path");
  path.setAttribute("d", ICONS[name]);
  svg.append(path);
  return svg;
}

function iconButton(name, label, onclick, props = {}) {
  return h("button", { type: "button", title: label, "aria-label": label, onclick, ...props }, icon(name));
}

/** Put new content in a part of the card, and keep the keyboard where it was. */
function refill(root, part, children) {
  const key = root.activeElement?.dataset?.key;
  part.replaceChildren(...children.flat().filter(Boolean));
  if (key) {
    for (const node of part.querySelectorAll("[data-key]")) {
      if (node.dataset.key === key) {
        node.focus();
        break;
      }
    }
  }
}

// The parts of the card above the library, in the order they are shown.
const PARTS = ["name", "notice", "now", "progress", "controls", "speaker"];

const Base = globalThis.HTMLElement ?? class {};

class StreamlineSoundCard extends Base {
  static getStubConfig(hass) {
    return { entity: findPlayers(hass)[0] ?? "" };
  }

  static getConfigForm() {
    return {
      schema: [
        {
          name: "entity",
          required: true,
          selector: { entity: { filter: { integration: DOMAIN, domain: "media_player" } } },
        },
        { name: "name", selector: { text: {} } },
        { name: "library", default: true, selector: { boolean: {} } },
      ],
      computeLabel: (schema) =>
        ({ entity: "SOUND player", name: "Name", library: "Show the library" })[schema.name],
      computeHelper: (schema) =>
        ({
          entity: "The player the Streamline SOUND integration made for your server.",
          name: "A heading for the card. Leave empty for none.",
          library: "Browse artists, albums and recently added music on the card.",
        })[schema.name],
    };
  }

  setConfig(config) {
    if (!config?.entity || typeof config.entity !== "string") {
      throw new Error("Choose the SOUND player: set 'entity' to its media_player entity.");
    }
    if (!config.entity.startsWith("media_player.")) {
      throw new Error("'entity' must be a media player.");
    }
    if (this._config?.entity !== config.entity) {
      this._library = new Library((message) => this._hass.callWS(message), config.entity);
    }
    this._config = config;
    this._shown = undefined;
    this._render();
  }

  set hass(hass) {
    this._hass = hass;
    // Home Assistant hands over a new object on every change in the house.
    // Only a change of the player is worth drawing again.
    if (hass?.states[this._config?.entity] !== this._shown) this._render();
  }

  get hass() {
    return this._hass;
  }

  // Set by Home Assistant while the card is shown in the card picker or editor.
  set preview(value) {
    this._preview = value === true;
    this._renderLibrary();
  }

  get preview() {
    return this._preview === true;
  }

  connectedCallback() {
    // Moves the progress bar. It asks nobody anything.
    this._tick = setInterval(() => this._showProgress(), 1000);
    this._render();
  }

  disconnectedCallback() {
    clearInterval(this._tick);
    this._tick = undefined;
  }

  getCardSize() {
    return this._config?.library === false ? 4 : 10;
  }

  getGridOptions() {
    return { columns: 12, min_columns: 6, rows: "auto" };
  }

  async _act(service, data = {}) {
    try {
      await this._hass.callService("media_player", service, data, { entity_id: this._config.entity });
    } catch {
      // Home Assistant has said why. A choice that was refused changes
      // nothing in the player, so nothing would draw the menu or the slider
      // again, and it would stay on show. Draw them from the player.
      this._parts.controls.shows = undefined;
      this._parts.speaker.shows = undefined;
      this._render();
    }
  }

  _render() {
    if (!this._config || !this._hass) return;
    if (!this.shadowRoot) {
      this.attachShadow({ mode: "open" });
      // Each part has its own place and is drawn again only when what it
      // shows has changed. A speaker that reports every few seconds must
      // not take an open menu or a list away from under somebody's hand.
      this._parts = {};
      const hosts = PARTS.map((name) => (this._parts[name] = { host: h("div"), shows: undefined }).host);
      this._libraryHost = h("div");
      this.shadowRoot.append(h("style", {}, STYLE), h("ha-card", {}, hosts, this._libraryHost));
    }
    const stateObj = this._hass.states[this._config.entity];
    const view = describe(stateObj);
    const wasUsable = this._view?.found && this._view.available;
    this._shown = stateObj;
    this._view = view;
    const usable = view.found && view.available;
    this._stale = false;
    this._draw("name", this._config.name ?? "", () =>
      this._config.name ? [h("h2", { class: "name" }, this._config.name)] : [],
    );
    this._draw("notice", usable ? "" : view.found ? "unavailable" : `missing ${this._config.entity}`, () => {
      if (usable) return [];
      return view.found
        ? [h("p", { class: "notice" }, "The SOUND player is not available.")]
        : [h("p", { class: "notice", role: "alert" }, `Entity not found: ${this._config.entity}`)];
    });
    this._draw(
      "now",
      usable ? JSON.stringify([view.title, view.byline, view.picture, view.queue, view.hasQueue]) : "",
      () => (usable ? [this._nowPlaying(view)] : []),
    );
    this._draw("progress", usable ? "shown" : "", () => {
      this._progressRow = null;
      return usable ? [this._progress()] : [];
    });
    this._draw(
      "controls",
      usable
        ? JSON.stringify([view.playing, view.busy, view.hasQueue, view.can, view.pauseStops, view.shuffle, view.repeat, view.muted, view.volume])
        : "",
      () => (usable ? [this._controls(view)] : []),
    );
    this._draw("speaker", usable ? JSON.stringify([view.speakers, view.speaker]) : "", () =>
      usable ? [this._speaker(view)] : [],
    );
    this._showProgress();
    if (!usable) this._library.reset();
    // The library is drawn again only when it changes, or when the player
    // comes or goes: a new track must not move a list somebody is reading.
    if (usable !== wasUsable || !this._libraryHost.hasChildNodes()) this._renderLibrary();
  }

  _draw(name, shows, make) {
    const part = this._parts[name];
    if (part.shows === shows) return;
    if (name === "controls" && this.shadowRoot.querySelector('input[type="range"]:active')) {
      // The volume is being dragged. Drawing now would take the slider away
      // from under the finger; its own handler draws when it is let go.
      this._stale = true;
      return;
    }
    part.shows = shows;
    refill(this.shadowRoot, part.host, make());
  }

  _renderLibrary() {
    if (!this._libraryHost || !this._view) return;
    const usable = this._view.found && this._view.available && this._config.library !== false;
    refill(this.shadowRoot, this._libraryHost, usable ? [this._libraryPart()] : []);
  }

  _nowPlaying(view) {
    const cover = view.picture
      ? h("img", { src: this._hass.hassUrl ? this._hass.hassUrl(view.picture) : view.picture, alt: "" })
      : icon("note");
    return h(
      "div",
      { class: "now" },
      h("div", { class: "cover" }, cover),
      h(
        "div",
        { class: "words" },
        h("div", { class: "title" }, view.title || (view.hasQueue ? "" : "Nothing is playing")),
        view.byline ? h("div", { class: "byline" }, view.byline) : null,
        view.queue ? h("div", { class: "queue" }, `Track ${view.queue}`) : null,
      ),
    );
  }

  _progress() {
    this._bar = h("div");
    this._time = h("span");
    this._length = h("span");
    this._progressRow = h(
      "div",
      { class: "progress" },
      this._time,
      h("div", { class: "bar", role: "progressbar", "aria-label": "Position in the track" }, this._bar),
      this._length,
    );
    return this._progressRow;
  }

  _showProgress() {
    if (!this._progressRow || !this._view?.found) return;
    const stateObj = this._hass.states[this._config.entity];
    const position = positionAt(stateObj, Date.now());
    const duration = this._view.duration;
    const known = position !== null && duration > 0;
    this._progressRow.hidden = !known;
    if (!known) return;
    this._bar.style.width = `${Math.min(100, (position / duration) * 100)}%`;
    this._time.textContent = formatTime(position);
    this._length.textContent = formatTime(duration);
  }

  _controls(view) {
    // The main button pauses only where a pause holds the track. On a
    // speaker where it would stop it, and while a speaker is getting a
    // track ready, the button says what it does: Stop.
    const pauses = view.playing && view.can.pause && !view.pauseStops;
    const stops = !pauses && (view.playing || view.busy);
    const toggle = pauses
      ? iconButton("pause", "Pause", () => this._act("media_pause"), { class: "main", "data-key": "toggle" })
      : stops
        ? iconButton("stop", "Stop", () => this._act("media_stop"), { class: "main", "data-key": "toggle" })
        : iconButton("play", "Play", () => this._act("media_play"), {
            class: "main",
            "data-key": "toggle",
            disabled: !view.hasQueue,
          });
    const row = [
      iconButton("previous", "Previous track", () => this._act("media_previous_track"), {
        "data-key": "previous",
        disabled: !view.hasQueue,
      }),
      toggle,
      iconButton("next", "Next track", () => this._act("media_next_track"), {
        "data-key": "next",
        disabled: !view.hasQueue,
      }),
      // Always in its place, so no button moves under a finger when a track
      // starts. A paused speaker is let go of with it, and so is one the
      // player has lost track of: Stop reaches the speaker that last got a
      // track. Off only while the main button is Stop itself.
      iconButton("stop", "Stop", () => this._act("media_stop"), { "data-key": "stop", disabled: stops }),
    ];
    if (view.can.shuffle) {
      row.push(
        iconButton(
          "shuffle",
          view.shuffle ? "Shuffle is on" : "Shuffle is off",
          () => this._act("shuffle_set", { shuffle: !view.shuffle }),
          { "data-key": "shuffle", "aria-pressed": String(view.shuffle) },
        ),
      );
    }
    if (view.can.repeat) {
      row.push(
        iconButton(
          "repeat",
          REPEAT_LABEL[view.repeat],
          () => this._act("repeat_set", { repeat: nextRepeat(view.repeat) }),
          { "data-key": "repeat", "aria-pressed": String(view.repeat !== "off") },
        ),
      );
    }
    row.push(h("span", { class: "spacer" }));
    if (view.can.mute) {
      row.push(
        iconButton(
          view.muted ? "muted" : "volume",
          view.muted ? "Unmute" : "Mute",
          () => this._act("volume_mute", { is_volume_muted: !view.muted }),
          { "data-key": "mute", "aria-pressed": String(view.muted) },
        ),
      );
    }
    if (view.can.volume && view.volume !== null) {
      // Draw what was held back while the slider was being dragged, once
      // the finger is off it. Also when it is let go where it was, which
      // changes nothing and so sends nothing.
      const letGo = () => this._stale && setTimeout(() => this._render(), 0);
      row.push(
        h("input", {
          type: "range",
          min: "0",
          max: "100",
          step: "1",
          value: String(Math.round(view.volume * 100)),
          "aria-label": "Volume",
          "data-key": "volume",
          onchange: (event) => {
            this._act("volume_set", { volume_level: Number(event.target.value) / 100 });
            letGo();
          },
          onpointerup: letGo,
          onpointercancel: letGo,
        }),
      );
    }
    return h("div", { class: "row" }, row);
  }

  _speaker(view) {
    // A speaker that is not in the list is not shown as chosen: a menu
    // with no option marked shows its first one, which would be a lie.
    const chosen = view.speakers.includes(view.speaker) ? view.speaker : "";
    const options = view.speakers.map((name) => h("option", { value: name, selected: name === chosen }, name));
    if (!chosen) {
      options.unshift(
        h("option", { value: "", selected: true, disabled: true }, view.speakers.length ? "Pick a speaker" : "No speaker found"),
      );
    }
    return h(
      "label",
      { class: "speaker" },
      "Speaker",
      h(
        "select",
        {
          "data-key": "speaker",
          disabled: !view.speakers.length,
          onchange: (event) => event.target.value && this._act("select_source", { source: event.target.value }),
        },
        options,
      ),
    );
  }

  _libraryPart() {
    const library = this._library;
    if (this.preview) {
      // In the card editor's preview, show what goes here and ask nothing.
      return h(
        "div",
        { class: "library" },
        h("p", { class: "notice" }, "Browse artists, albums and recently added music here."),
      );
    }
    if (!library.current && !library.loading && !library.error) {
      // The top level. Home Assistant answers it without asking SOUND.
      this._open(null);
    }
    const here = library.current;
    const part = h("div", { class: "library" });
    part.append(
      h(
        "div",
        { class: "where" },
        library.canGoBack ? iconButton("back", "Back", () => this._back(), { "data-key": "back" }) : null,
        h("span", { class: "place" }, here?.title ?? "Library"),
        here?.can_play
          ? [
              h("button", { type: "button", class: "text", "data-key": "play-all", onclick: () => this._play(here) }, "Play"),
              h(
                "button",
                { type: "button", class: "text", "data-key": "add-all", onclick: () => this._play(here, { enqueue: "add" }) },
                "Add to queue",
              ),
            ]
          : null,
      ),
    );
    if (library.error) {
      part.append(
        h("p", { class: "error", role: "alert" }, library.error),
        h("button", { type: "button", class: "text", "data-key": "retry", onclick: () => this._retry() }, "Try again"),
      );
    } else if (library.loading && !here) part.append(h("p", { class: "notice" }, "Loading…"));
    if (here) {
      // Also under an error: the place the reader was on stays usable.
      const children = here.children ?? [];
      if (!children.length) part.append(h("p", { class: "notice" }, "Nothing here."));
      part.append(h("ul", { "aria-busy": String(library.loading) }, children.map((item) => this._item(item, here))));
    }
    return part;
  }

  _item(item, parent) {
    const thumb = item.thumbnail
      ? // Lazy first: an address set before it may be fetched at once.
        h("img", { loading: "lazy", alt: "", src: item.thumbnail })
      : h("span", { class: "thumb" }, icon(item.can_expand ? "folder" : "note"));
    const open = h(
      "button",
      {
        type: "button",
        class: "open",
        "data-key": `open ${item.media_content_id}`,
        title: item.can_expand ? `Open ${item.title}` : `Play ${item.title}`,
        onclick: () => (item.can_expand ? this._open(item) : this._play(item, { parent })),
      },
      thumb,
      h("span", { class: "label" }, item.title),
    );
    const extra = [];
    if (item.can_play && item.can_expand) {
      extra.push(
        iconButton("play", `Play ${item.title}`, () => this._play(item), { "data-key": `play ${item.media_content_id}` }),
      );
    }
    if (item.can_play) {
      extra.push(
        iconButton("add", `Add ${item.title} to the queue`, () => this._play(item, { enqueue: "add" }), {
          "data-key": `add ${item.media_content_id}`,
        }),
      );
    }
    return h("li", {}, open, extra);
  }

  async _open(item) {
    const done = this._library.open(item);
    // Show that the place is loading, but not from inside a drawing of the
    // library that is still going on (the first look at the top level).
    if (item) this._renderLibrary();
    if (await done) this._renderLibrary();
  }

  async _retry() {
    const done = this._library.retry();
    this._renderLibrary();
    if (await done) this._renderLibrary();
  }

  _back() {
    this._library.back();
    this._renderLibrary();
  }

  _play(item, options) {
    return this._act("play_media", playData(item, options));
  }
}

if (globalThis.customElements && !customElements.get(CARD_TYPE)) {
  customElements.define(CARD_TYPE, StreamlineSoundCard);
  window.customCards = window.customCards || [];
  window.customCards.push({
    type: CARD_TYPE,
    name: "SOUND player",
    description: "Pick the speaker for your SOUND library, control what is playing, and browse artists and albums.",
    preview: true,
    documentationURL: "https://github.com/Streamline-Foundation/home-assistant-sound#the-card",
    // Offered in the card picker when somebody picks a SOUND player there.
    getEntitySuggestion: (hass, entityId) =>
      findPlayers(hass).includes(entityId) ? { config: { type: `custom:${CARD_TYPE}`, entity: entityId } } : null,
  });
}

export { StreamlineSoundCard };
