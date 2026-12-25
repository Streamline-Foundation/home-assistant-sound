/**
 * Just enough of a page to run the card in Node: elements that hold
 * children, attributes and listeners. No layout, no parsing of markup. The
 * card builds its content node by node, so this is all it needs.
 */

export class FakeNode {
  constructor(tag) {
    this.tagName = tag.toUpperCase();
    this.children = [];
    this.parent = null;
    this.attributes = {};
    this.listeners = {};
    this.dataset = {};
    this.style = {};
    this.text = "";
    // How often the content of this node was replaced: a node that was not
    // touched keeps an open menu open and a list where it was scrolled to.
    this.replaced = 0;
    // Properties the card sets directly when an element has them.
    this.className = "";
    this.title = "";
    this.hidden = false;
    this.disabled = false;
    if (tag === "img") {
      Object.assign(this, { alt: "", loading: "" });
      // A browser may start fetching a picture as soon as it has an address.
      // What `loading` said at that moment is kept, for the test of the order.
      let src = "";
      Object.defineProperty(this, "src", {
        enumerable: true,
        get: () => src,
        set: (value) => {
          src = value;
          this.loadingAtSrc = this.loading;
        },
      });
    }
    // `active` stands for a finger or the mouse held down on the element.
    if (tag === "input") Object.assign(this, { type: "text", min: "", max: "", step: "", value: "", active: false });
    if (tag === "button") this.type = "submit";
    if (tag === "option") Object.assign(this, { value: "", selected: false });
    if (tag === "select") this.value = "";
  }

  append(...nodes) {
    for (const node of nodes) {
      const child = typeof node === "string" ? Object.assign(new FakeNode("#text"), { text: node }) : node;
      child.parent = this;
      this.children.push(child);
    }
  }

  replaceChildren(...nodes) {
    this.replaced += 1;
    for (const child of this.children) child.parent = null;
    this.children = [];
    this.append(...nodes);
  }

  hasChildNodes() {
    return this.children.length > 0;
  }

  setAttribute(name, value) {
    this.attributes[name] = String(value);
    if (name.startsWith("data-")) this.dataset[name.slice(5)] = String(value);
  }

  getAttribute(name) {
    return this.attributes[name] ?? null;
  }

  addEventListener(type, listener) {
    (this.listeners[type] ??= []).push(listener);
  }

  /** Do what a person does: click, or change a value. */
  fire(type, changes = {}) {
    Object.assign(this, changes);
    for (const listener of this.listeners[type] ?? []) listener({ target: this, type });
  }

  focus() {
    root(this).activeElement = this;
  }

  get textContent() {
    return this.text + this.children.map((child) => child.textContent).join("");
  }

  set textContent(value) {
    this.children = [];
    this.text = String(value);
  }

  /** Every element below this one, in page order. */
  all() {
    return this.children.flatMap((child) => (child.tagName === "#TEXT" ? [] : [child, ...child.all()]));
  }

  // The two selectors the card itself uses.
  querySelector(selector) {
    if (selector === 'input[type="range"]:active') {
      return this.all().find((node) => node.tagName === "INPUT" && node.type === "range" && node.active) ?? null;
    }
    return this.querySelectorAll(selector)[0] ?? null;
  }

  querySelectorAll(selector) {
    if (selector === "[data-key]") return this.all().filter((node) => "key" in node.dataset);
    throw new Error(`The fake page does not know the selector ${selector}`);
  }
}

function root(node) {
  let top = node;
  while (top.parent) top = top.parent;
  return top;
}

class FakeElement extends FakeNode {
  constructor() {
    super("streamline-sound-card");
    this.shadowRoot = null;
    this.isConnected = false;
  }

  attachShadow() {
    this.shadowRoot = new FakeNode("#shadow-root");
    this.shadowRoot.activeElement = null;
    return this.shadowRoot;
  }
}

/**
 * The option a browser shows in a select: the one marked as selected, or
 * else the first one that is not disabled, whether or not it was picked.
 */
export function shownOption(select) {
  const options = select.children.filter((node) => node.tagName === "OPTION");
  return options.find((option) => option.selected) ?? options.find((option) => !option.disabled) ?? null;
}

/** Put the fake page in place, and return what a test needs from it. */
export function installPage() {
  const defined = new Map();
  const timers = [];
  const later = [];
  globalThis.HTMLElement = FakeElement;
  globalThis.document = {
    createElement: (tag) => new FakeNode(tag),
    createElementNS: (_namespace, tag) => new FakeNode(tag),
  };
  globalThis.customElements = {
    define: (name, constructor) => defined.set(name, constructor),
    get: (name) => defined.get(name),
  };
  globalThis.window = globalThis;
  // Timers are counted, not run: nothing in a test waits on real time.
  globalThis.setInterval = (callback, delay) => timers.push({ callback, delay }) && timers.length;
  globalThis.clearInterval = () => {};
  // What the card puts off is kept, for a test to run when it chooses.
  globalThis.setTimeout = (callback) => later.push(callback);
  return { defined, timers, later };
}
