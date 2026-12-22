// bot-text.js — the one safe way to put words from a bot or a computer on a page.
//
// The rule: they are only ever text. Everything here is built from createElement and text nodes, so nothing a bot
// writes is ever parsed as HTML. The page passes in its own document; this file imports nothing.
//
//   plainText(document, value)     a name, title or reason: one <bdi>, so its direction cannot reorder its neighbours
//   messageNodes(document, value)  a message: **bold**, `inline code`, bullet lines and line breaks, the rest literal
//   webLink(document, value)       an address: a link only when it opens the site it shows, otherwise plain text
//   opensAsShown(value)            that link rule as a yes or no
//
// Hidden and direction-changing characters, such as [U+202E], are written out in a <span class="text-mark">. That
// includes a tab, and the invisible character after some emoji (U+FE0F).
//
// app.js is older than these rules and must look as it always has, so it alone uses two looser ones: messageNodes with
// `asSent`, which leaves hidden characters as they were sent, and isWebAddress. New pages should use neither.

// The website's list and its rule for stacked accents (visibleParts and hasHidden in its lib/team-card.ts): change both
// together. team-start.js has a shorter list of its own, for characters it drops.
const HIDDEN = /(?!\u200d)[\p{Cc}\p{Cf}\p{Zl}\p{Zp}\p{Co}\p{Cn}\p{Cs}\u115F\u1160\u3164\uFFA0\u180B-\u180D\u180F\uFE00-\uFE0F\u{E0100}-\u{E01EF}]/u;
const MARK = /\p{M}/u;
const MARKS_SHOWN = 2;

// A splitter turns text into parts. This one writes hidden characters out, and counts stacked accents from one call
// to the next, so formatting cannot start the count again within a line.
function writtenOut() {
  let marks = 0;
  return (value) => {
    const parts = [];
    let text = "";
    for (const char of value) {
      marks = MARK.test(char) ? marks + 1 : 0;
      if (!HIDDEN.test(char) && marks <= MARKS_SHOWN) { text += char; continue; }
      if (text) parts.push({ text, mark: false });
      text = "";
      parts.push({ text: `[U+${char.codePointAt(0).toString(16).toUpperCase().padStart(4, "0")}]`, mark: true });
    }
    if (text) parts.push({ text, mark: false });
    return parts;
  };
}
const leftAsSent = (text) => [{ text, mark: false }];

export const visibleParts = (value) => writtenOut()(value);
export const hasHidden = (value) => visibleParts(value).some((part) => part.mark);

function put(document, parent, parts) {
  for (const { text, mark } of parts) {
    if (!mark) { parent.append(document.createTextNode(text)); continue; }
    const node = document.createElement("span");
    node.className = "text-mark";
    node.textContent = text;
    parent.append(node);
  }
}

export function plainText(document, value) {
  const node = document.createElement("bdi");
  put(document, node, visibleParts(String(value ?? "")));
  return node;
}

const INLINE = /\*\*([^*\n]+?)\*\*|`([^`\n]+)`/g;
// (?!\s) changes no match: it stops a long run of spaces being tried again at every length.
const BULLET = /^(\s{0,3}[-*•]\s+)(?!\s)(.*)$/;

function putFormatted(document, parent, text, split) {
  let last = 0;
  for (const match of text.matchAll(INLINE)) {
    if (match.index > last) put(document, parent, split(text.slice(last, match.index)));
    const node = document.createElement(match[1] !== undefined ? "strong" : "code");
    put(document, node, split(match[1] ?? match[2]));
    parent.append(node);
    last = match.index + match[0].length;
  }
  if (last < text.length) put(document, parent, split(text.slice(last)));
}

export function messageNodes(document, value, { asSent = false } = {}) {
  const out = [];
  let list = null;
  // A carriage return ends a line, as it does in HTML.
  for (const line of String(value ?? "").split(/\r\n?|\n/)) {
    const split = asSent ? leftAsSent : writtenOut();
    const bullet = BULLET.exec(line);
    // A bullet's own spaces are dropped, so a hidden character among them keeps the line as it was written.
    if (bullet && (asSent || !hasHidden(bullet[1]))) {
      if (!list) { list = document.createElement("ul"); list.className = "md-list"; out.push(list); }
      const item = document.createElement("li");
      putFormatted(document, item, bullet[2], split);
      list.append(item);
      continue;
    }
    if (out.length && !list) out.push(document.createElement("br"));
    list = null;
    const holder = document.createElement("span");
    holder.className = "md-line";
    putFormatted(document, holder, line, split);
    out.push(holder);
  }
  return out;
}

// app.js's check: an http or https address with no spaces, backslashes or sign-in details.
export function isWebAddress(value) {
  try {
    const url = new URL(value);
    return /^https?:\/\//i.test(value) && !/[\s\\]/u.test(value)
      && ["http:", "https:"].includes(url.protocol) && !url.username && !url.password;
  } catch { return false; }
}

// Also refuses hidden characters, and a site whose name the browser would change, such as one in look-alike letters.
export function opensAsShown(value) {
  if (!isWebAddress(value) || hasHidden(value)) return false;
  const { origin, protocol } = new URL(value);
  // The whole site name has to match. Only A to Z are lowered: toLowerCase() would also turn a Kelvin sign into a k.
  const shown = /^https?:\/\/[^/?#]*/i.exec(value)[0].replace(/[A-Z]/g, (letter) => letter.toLowerCase());
  return shown === origin || shown === origin + (protocol === "https:" ? ":443" : ":80");
}

export function webLink(document, value) {
  const address = String(value ?? ""), text = plainText(document, address);
  if (!opensAsShown(address)) return text;
  const link = document.createElement("a");
  link.href = address;
  link.target = "_blank";
  link.rel = "noopener noreferrer";
  link.append(text);
  return link;
}
