// Runs the key window's program (claudlobby/plane/key_window/window.js) on a small stand-in for a page, for
// tests/test_key_window_page.py. It reads one JSON line: the `source`, the `token` of the page, the `host` it came from, what
// the computer `answers` to each request in turn (a state, {"status": 403}, or "gone" for no answer), and what the person `does`:
//   {"type": {"the-NAME": "..."}}   {"press": "Save"}   {"paste": "...", "in": "the-NAME"}   {"key": "Enter", "in": "the-NAME"}
//   {"page": "pagehide"}            {"tick": "the-box"}            {"is_seen": false}            {} only lets time pass
// What the page waits for comes before each of these, but for one that is done `at_once`.
// A page for GitHub has a `link` and an `account` too, and its `path` and `search` when it comes back from there.
// It gives back what stood on the page after each of these, what is still in a field that was `taken` off it, what was asked,
// the forms that were `sent`, and the address at the end. No layout, no style and no real browser.
import {createContext, runInContext} from "node:vm";
import {readFileSync} from "node:fs";
import {setImmediate} from "node:timers/promises";

const {source, token, host, answers, does, link = "", account = "", path = "/key/open", search = ""} = JSON.parse(readFileSync(0, "utf8"));
const LINES = new Set(["main", "h1", "p", "ul", "li", "div", "form", "details", "summary", "label", "button", "textarea", "input", "pre"]);

class Node {
  constructor(tag) { Object.assign(this, {tag, inside: [], hears: {}, attributes: {}, className: ""}); }
  append(...more) { this.inside.push(...more.map(one => one instanceof Node ? one : String(one))); }
  replaceChildren(...more) { this.inside = []; this.append(...more); }
  setAttribute(name, value) { this.attributes[name] = String(value); }
  addEventListener(name, hears) { (this.hears[name] ??= []).push(hears); }
  focus() { focused = this; }
  submit() {
    if (!main.all.includes(this)) throw new Error("a form that is not on the page goes nowhere");
    sent.push({...this.attributes, fields: Object.fromEntries(this.all.filter(one => one.tag === "input").map(one => [one.attributes.name, one.value]))});
  }
  querySelectorAll(tags) { return this.all.filter(one => tags.split(", ").includes(one.tag)); }
  get firstChild() { return this.inside[0]; }
  get value() { return this.typed ?? this.attributes.value ?? ""; }
  set value(text) { this.typed = text; }
  get text() {
    const words = this.inside.map(one => one instanceof Node ? one.text : one).join("");
    return this.hidden ? "" : LINES.has(this.tag) ? `\n${words}\n` : words;
  }
  /** Everything beneath, itself first. */
  get all() { return [this, ...this.inside.flatMap(one => one instanceof Node ? one.all : [])]; }
  async happens(name, event = {}) {
    for (const hears of this.hears[name] ?? []) hears(event);
    await settle();
  }
}
for (const name of ["hidden", "disabled"]) {
  Object.defineProperty(Node.prototype, name, {get() { return name in this.attributes; },
    set(is) { if (is) this.attributes[name] = ""; else delete this.attributes[name]; }});
}

const main = new Node("main"), page = new Node("window"), asked = [], made = [], sent = [];
let isClosed = false, isMarked = true, focused = null, waits = [];
const location = {hostname: host, origin: host === "127.0.0.1" ? "http://127.0.0.1:51234" : `https://${host}`, pathname: path, search};
const seenBy = {state: "visible", once: []};
const settle = async () => { for (let turn = 0; turn < 20; turn++) await setImmediate(); };
const context = createContext({
  Node, location, scrollTo() {}, URLSearchParams,
  setTimeout: (go, after) => { const one = {go, after}; waits.push(one); return one; },
  clearTimeout: one => { waits = waits.filter(each => each !== one); },
  history: {replaceState(_state, _title, to) { [location.pathname, location.search] = [to, ""]; }},
  window: {close() { isClosed = true; }}, addEventListener: (name, hears) => page.addEventListener(name, hears),
  document: {createElement: tag => made[made.push(new Node(tag)) - 1], createElementNS: (_space, tag) => new Node(tag),
    get visibilityState() { return seenBy.state; }, addEventListener: (_name, hears, {once}) => { if (once) seenBy.once.push(hears); },
    getElementById: () => main, querySelector: () => ({content: token, dataset: {link, account}, remove() { isMarked = false; }})},
  async fetch(path, {body, ...options}) {
    asked.push({path, ...options, body: JSON.parse(body)});
    if (location.search) throw new Error("the code is still in the address");
    if (asked.at(-1).body.step === "end") return {status: 200, ok: true, json: async () => ({state: "ended"})};
    const answer = answers.shift() ?? "never";
    if (answer === "never") return new Promise(() => {});
    if (answer === "gone") throw new Error("gone");
    const {status = 200, ...state} = answer;
    return {status, ok: status === 200, json: async () => ({...state, at: asked.length})};
  }});

const fields = () => main.querySelectorAll("input, textarea");
const seen = () => ({title: main.firstChild?.text.trim(), text: main.text.split(/\n+/).map(line => line.trim()).filter(Boolean),
  buttons: main.all.filter(one => one.tag === "button").map(one => [one.inside.join(""), !one.disabled]),
  fields: Object.fromEntries(fields().map(one => [one.attributes.id, {...one.attributes, tag: one.tag, value: one.value}])),
  code: main.all.filter(one => one.tag === "code").map(one => one.text), pre: main.all.filter(one => one.tag === "pre").map(one => one.text),
  links: main.all.filter(one => one.tag === "a").map(one => ({words: one.text, ...one.attributes})),
  waits: waits.map(one => one.after), isClosed, isMarked,
  focus: focused?.attributes.id ?? focused?.tag,
  taken: made.filter(one => one.typed && !main.all.includes(one)).map(one => one.typed)});

runInContext(source, context, {filename: "window.js"});
await settle();
const views = [seen()];
const timePasses = () => { for (const one of waits.splice(0)) one.go(); };
for (const one of does) {
  if (!one.at_once) timePasses();
  if (one.type) for (const field of fields()) if (field.attributes.id in one.type) {
    field.value = one.type[field.attributes.id];
    await field.happens("input");
  }
  if (one.tick) fields().find(each => each.attributes.id === one.tick).checked = true;
  if ("is_seen" in one) {
    seenBy.state = one.is_seen ? "visible" : "hidden";
    for (const hears of seenBy.once.splice(0)) hears();
  }
  if (one.press) {
    const button = main.all.find(each => each.tag === "button" && each.inside.join("") === one.press && !each.disabled);
    if (!button) throw new Error(`no button "${one.press}" among ${JSON.stringify(seen().buttons)}`);
    await button.happens("click");
  }
  let isStopped = false;
  if (one.paste) await fields().find(each => each.attributes.id === one.in).happens("paste",
    {clipboardData: {getData: () => one.paste}, preventDefault() { isStopped = true; }});
  if (one.key) await fields().find(each => each.attributes.id === one.in).happens("keydown", {key: one.key});
  if (one.page) await page.happens(one.page, {persisted: Boolean(one.persisted)});
  await settle();
  views.push({...seen(), isStopped});
}
timePasses();
console.log(JSON.stringify({views, asked, sent, address: location.pathname + location.search}));
