// The workspace's layout (plane/ui/phone-layout.js): the breakpoint switch, the Menu drawer (open, close, focus kept
// inside and returned), the pinned request bar, the one-line recipient, the tabs and ▾'s team menu, and that every
// control the old phone layout showed is still in the view, moved and never copied, and goes back where it was.
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { mountPhoneLayout, mountWorkspaceTabs, markViewControls, PHONE_QUERY, MENU_TEXT, RELEASE_EVENT, TABS, TAB_KEY, PAGE_TEXT, START_TEXT, SWITCH_TEXT } from '../claudlobby/plane/ui/phone-layout.js';

// The selectors the layout asks for: tag, #id, .class, [attr] and [attr="value"], :checked, :not([...]), in lists.
const camel = name => name.replace(/-([a-z])/g, (_, c) => c.toUpperCase());
// A string property stands for its reflected attribute (type, href); a dialog's open flag for [open].
const attrOf = (n, name) => name.startsWith('data-') ? n.dataset[camel(name.slice(5))]
  : n.attributes[name] ?? (name === 'open' ? (n.open ? '' : undefined) : typeof n[name] === 'string' && n[name] ? n[name] : undefined);
function selects(n, selector) {
  if (!n?.tagName || n.tagName === '#COMMENT') return false;
  return selector.split(/,(?![^(]*\))/).some(part => {
    const token = /([a-z]+)|#([\w-]+)|\.([\w-]+)|\[([\w-]+)(?:="([^"]*)")?\]|:(checked)|:not\(([^)]*)\)/gy;
    const text = part.trim(); let ok = true, at = 0;
    for (let m; ok && at < text.length && (m = token.exec(text)); at = token.lastIndex) {
      const [, tag, id, cls, attr, value, checked, not] = m;
      if (tag) ok = n.tagName === tag.toUpperCase();
      else if (id) ok = n.id === id;
      else if (cls) ok = n.className.split(/\s+/).includes(cls);
      else if (attr) { const v = attrOf(n, attr); ok = v !== undefined && (value === undefined || String(v) === value); }
      else if (checked) ok = !!n.checked;
      else if (not) ok = !selects(n, not);
    }
    return ok && at === text.length;
  });
}

// A small DOM: tree moves, attributes, focus, listeners and a switchable media query.
function dom({setupFocus = 'shared', reconnect = false} = {}) {
  const ids = new Map(), docListeners = [];
  const inTree = (node, root) => { for (let n = node; n; n = n.parentNode) if (n === root) return true; return false; };
  let documentRef;
  class Node {
    constructor(tag) { this.tagName = tag.toUpperCase(); this.children = []; this.parentNode = null; this.dataset = {}; this.attributes = {};
      this.listeners = []; this.hidden = false; this.disabled = false; this.textContent = ''; this.className = ''; this.value = ''; this.checked = false;
      this.inert = false; this.style = {height:'', setProperty(k, v) { this[k] = v; }, removeProperty(k) { delete this[k]; }}; this._id = ''; }
    set id(value) { this._id = value; ids.set(value, this); } get id() { return this._id; }
    get isConnected() { for (let n = this; n; n = n.parentNode) if (n === documentRef.documentElement) return true; return false; }
    get nextSibling() { const s = this.parentNode?.children; return s ? s[s.indexOf(this) + 1] ?? null : null; }
    get classList() { const names = () => this.className.split(/\s+/).filter(Boolean);
      return {contains:n => names().includes(n), add:n => { if (!names().includes(n)) this.className = [...names(), n].join(' '); },
        toggle:(n, force = !names().includes(n)) => { this.className = [...names().filter(x => x !== n), ...(force ? [n] : [])].join(' '); return force; }}; }
    detach(node) { if (documentRef && documentRef.activeElement !== documentRef.body && inTree(documentRef.activeElement, node)) documentRef.activeElement = documentRef.body;
      if (node.parentNode) node.parentNode.children = node.parentNode.children.filter(c => c !== node); node.parentNode = this; return node; }
    append(...nodes) { for (const n of nodes) this.children.push(this.detach(n)); }
    prepend(...nodes) { this.children.unshift(...nodes.map(n => this.detach(n))); }
    insertBefore(node, ref) { this.detach(node); const at = ref ? this.children.indexOf(ref) : -1; if (at < 0) this.children.push(node); else this.children.splice(at, 0, node); }
    remove() { if (this.parentNode) this.parentNode.children = this.parentNode.children.filter(c => c !== this); this.parentNode = null; }
    setAttribute(k, v) { this.attributes[k] = String(v); } getAttribute(k) { return this.attributes[k] ?? null; }
    removeAttribute(k) { delete this.attributes[k]; }
    replaceChildren(...nodes) { for (const c of this.children) c.parentNode = null; this.children = []; this.append(...nodes); }
    querySelectorAll(q) { return this.children.flatMap(c => [c, ...c.querySelectorAll('*any*')]).filter(n => q === '*any*' || selects(n, q)); }
    querySelector(q) { return this.querySelectorAll(q)[0] ?? null; }
    closest(q) { for (let n = this; n && n.tagName !== '#DOCUMENT'; n = n.parentNode) if (selects(n, q)) return n; return null; }
    addEventListener(type, fn, options) { this.listeners.push({type, fn, capture:options === true || !!options?.capture}); }
    removeEventListener(type, fn) { this.listeners = this.listeners.filter(l => l.type !== type || l.fn !== fn); }
    focus() { documentRef.activeElement = this; }
    click() { if (!this.disabled) dispatch(this, 'click', {detail:1}); }
  }
  // Capture runs from the document down to the target, then the press bubbles back up to the document.
  function dispatch(target, type, extra = {}) {
    const event = {type, target, defaultPrevented:false, preventDefault() { this.defaultPrevented = true; }, ...extra};
    const path = []; for (let n = target; n; n = n.parentNode) path.push(n);
    for (const l of docListeners.filter(l => l.type === type && l.capture)) l.fn(event);
    for (const n of [...path].reverse()) for (const l of n.listeners.filter(l => l.type === type && l.capture)) l.fn(event);
    for (const n of path) for (const l of n.listeners.filter(l => l.type === type && !l.capture)) l.fn(event);
    for (const l of docListeners.filter(l => l.type === type && !l.capture)) l.fn(event);
    return event;
  }
  const el = (tag, {id, cls, text, parent, ...rest} = {}) => { const n = new Node(tag); if (id) n.id = id; if (cls) n.className = cls;
    if (text !== undefined) n.textContent = text; Object.assign(n, rest); parent?.append(n); return n; };
  const html = el('html'), body = el('body', {cls:'plane-workspace rooms-view', parent:html});
  documentRef = {documentElement:html, body, activeElement:body, defaultView:null,
    getElementById:id => { const n = ids.get(id); return n?.isConnected ? n : null; },
    createElement:tag => new Node(tag), createComment:() => new Node('#comment'),
    querySelectorAll:q => [html, ...html.querySelectorAll('*any*')].filter(n => selects(n, q)),
    querySelector(q) { return this.querySelectorAll(q)[0] ?? null; },
    addEventListener(type, fn, capture) { docListeners.push({type, fn, capture:!!capture}); },
    removeEventListener(type, fn) { const i = docListeners.findIndex(l => l.type === type && l.fn === fn); if (i >= 0) docListeners.splice(i, 1); }};
  // The page, as index.html lays it out, with a computer's parts and the composer mounted.
  const header = el('header', {parent:body}); el('h1', {text:'Claudfather', parent:header});
  const nav = el('nav', {id:'view-nav', parent:header});
  // The tabs carry their names in their ids; app.js adds data-tab from them on load (markViewControls, below).
  el('button', {id:'tab-rooms', cls:'pill ghost on', text:'Rooms', parent:nav}).dataset.view = 'channel';
  el('button', {id:'tab-tasks', cls:'pill ghost', text:'Tasks', parent:nav}).dataset.view = 'tasks';
  for (const name of ['Fleets','Hosts','Projects','Bots','Connectors']) el('button', {id:`tab-${name.toLowerCase()}`, cls:'pill ghost', text:name, parent:nav});
  const more = el('details', {cls:'workspace-tools', parent:nav}); el('summary', {text:'More', parent:more});
  const grid = el('button', {cls:'pill ghost', text:'All agents', parent:more}); grid.dataset.view = 'grid';
  const main = el('main', {parent:body});
  const fleet = el('section', {id:'rail-fleet', parent:main});
  const tab = el('button', {text:'web-app', parent:el('div', {id:'fleet-tabs', parent:fleet})}); tab.dataset.fleet = 'web-app';
  const bots = el('details', {cls:'sidebar-bots', parent:fleet}); el('summary', {text:'Bots in this team', parent:bots});
  const roster = el('div', {id:'fleet', parent:bots}); const bot = el('button', {cls:'bot-inspect', text:'lead', parent:roster}); bot.dataset.botInspect = 'bot-1';
  const session = el('div', {id:'owner-session', parent:el('details', {id:'computers-details', parent:fleet})});
  if (reconnect) session.dataset.reconnectRequired = '';
  const rail = el('section', {id:'rail-channel', parent:main});
  if (setupFocus) rail.dataset.setupFocus = setupFocus;
  const host = el('section', {id:'setup-focus', cls:'setup-focus', parent:rail});
  const parts = el('section', {cls:'workspace-parts', parent:host});
  const asks = el('div', {cls:'part-requests', parent:parts});
  el('button', {id:'part-requests-banner', cls:'pill setup-primary part-requests-banner', text:'1 request waiting for you', parent:asks});
  const list = el('ul', {cls:'parts-list', parent:parts});
  for (const [part, state, words] of [['computer','linked','Linked'], ['provider','linked','Linked'], ['bots','running','Running']]) {
    const row = el('li', {cls:'part', parent:list}); row.dataset.part = part; row.dataset.state = state;
    el('strong', {cls:'part-name', text:part, parent:row}); el('span', {cls:'part-status', text:words, parent:row});
  }
  const projects = el('div', {cls:'part-projects', parent:parts});
  el('button', {cls:'pill setup-primary', text:'New project', parent:projects}); el('button', {cls:'pill ghost', text:'Add a project', parent:projects});
  const heading = el('div', {cls:'room-heading', parent:rail});
  const titleGroup = el('div', {cls:'room-title-group', parent:heading}); el('h2', {id:'room-title', text:'web-app', parent:titleGroup});
  el('button', {id:'room-history-view', cls:'pill ghost', text:'My messages', parent:heading});
  el('button', {id:'team-settings', cls:'pill ghost', text:'Team settings', hidden:true, parent:heading});
  el('span', {cls:'room-options-arrow', text:' ▾', parent:el('button', {id:'room-options', cls:'pill ghost', text:'Filter', parent:heading})});
  const latest = el('span', {cls:'room-latest', parent:heading}); el('button', {id:'room-latest', text:'Jump to latest', parent:latest});
  el('input', {id:'search', parent:heading});
  const page = el('section', {id:'tab-page', hidden:true, parent:rail}); el('h2', {id:'tab-page-title', parent:page});
  el('p', {id:'tab-page-lede', parent:page}); el('p', {id:'tab-page-empty', hidden:true, parent:page});
  el('div', {id:'room-focus', parent:rail}); el('div', {id:'search-results', hidden:true, parent:rail});
  el('section', {id:'rail-right', hidden:true, parent:rail});
  const channel = el('div', {id:'channel', parent:rail, scrollHeight:2000, clientHeight:600, scrollTop:1400});
  const loop = el('section', {id:'work-loop', parent:rail}), form = el('form', {id:'work-form', parent:loop});
  const picker = el('fieldset', {id:'work-recipient', parent:form}); el('legend', {text:'To', parent:picker});
  const choices = el('div', {id:'work-recipient-choices', parent:picker});
  for (const [name, checked] of [['lead', true], ['engineer', false]]) {
    const label = el('label', {cls:'work-recipient-pill', parent:choices});
    el('input', {value:name, checked, parent:label}); el('span', {text:name, parent:label});
  }
  el('textarea', {id:'work-body', parent:form, scrollHeight:60}); el('button', {id:'work-send', text:'Send message', parent:form});
  markViewControls(documentRef);
  let matches = true; const mediaListeners = [];
  const window = {matchMedia:q => ({get matches() { return matches; }, media:q, addEventListener:(t, fn) => mediaListeners.push(fn), removeEventListener() {}})};
  return {document:documentRef, window, html, body, header, nav, main, rail, heading, host, parts, asks, channel, picker, choices, dispatch, el, bots, bot, tab,
    setPhone(value) { matches = value; for (const fn of mediaListeners) fn(); }};
}
const tree = root => [root, ...root.children.flatMap(tree)];
const shownIn = (node, root) => { for (let n = node; n; n = n.parentNode) { if (n.hidden) return false; if (n === root) return true; } return false; };
const where = (d, id) => d.document.getElementById(id);
const mount = (d, extra = {}) => mountPhoneLayout({document:d.document, window:d.window, MutationObserver:null, ResizeObserver:null, ...extra});
const homeOf = node => [node.parentNode, node.parentNode.children.indexOf(node)];

test('the breakpoint is one phone width, and the page switches at it both ways', () => {
  assert.equal(PHONE_QUERY, '(max-width: 700px)');
  const d = dom(), layout = mount(d);
  assert.equal(d.html.dataset.phoneLayout, 'messenger');
  assert.equal(layout.messenger, true);
  d.setPhone(false);
  assert.equal(d.html.dataset.phoneLayout, undefined);
  assert.equal(layout.messenger, false);
  d.setPhone(true);
  assert.equal(d.html.dataset.phoneLayout, 'messenger');
});

test('every control the old phone layout showed is still in the view, moved not copied, and goes back in place', () => {
  const d = dom();
  d.setPhone(false);
  const layout = mount(d);
  const controls = ['Rooms','Tasks','Fleets','Hosts','Projects','Bots','Connectors','All agents','My messages','Filter','Team settings','New project','Add a project',
    '1 request waiting for you','Jump to latest','Send message','web-app'];
  const nodes = controls.map(text => tree(d.html).filter(n => n.tagName === 'BUTTON' && n.textContent === text));
  for (const [i, found] of nodes.entries()) assert.equal(found.length, 1, `${controls[i]} is one control`);
  const homes = new Map(nodes.map(([n]) => [n, homeOf(n)]));
  const desktopRows = tree(d.host).filter(n => n.dataset.part).map(n => n.dataset.part);
  d.setPhone(true);
  for (const [i, [node]] of nodes.entries()) {
    assert.ok(node.isConnected, `${controls[i]} stays in the page`);
    assert.equal(tree(d.html).filter(n => n.tagName === 'BUTTON' && n.textContent === controls[i]).length, 1, `${controls[i]} is never copied`);
  }
  // Menu holds the tabs (and More) and nothing else; the chat keeps its own filters; the pages' parts stay home.
  const drawn = tree(layout.drawer).filter(n => n.tagName === 'BUTTON' && n.textContent !== MENU_TEXT.close).map(n => n.textContent);
  assert.deepEqual(drawn, ['Rooms','Tasks','Fleets','Hosts','Projects','Bots','Connectors','All agents']);
  for (const text of ['1 request waiting for you','Jump to latest','Send message','My messages','Filter','Team settings'])
    assert.ok(tree(d.rail).some(n => n.textContent === text), `${text} stays with the chat`);
  for (const text of ['My messages','Filter','Team settings'])
    assert.ok(tree(d.heading).some(n => n.textContent === text), `${text} is on the chat's bar`);
  assert.deepEqual(tree(d.host).filter(n => n.dataset.part).map(n => n.dataset.part), desktopRows, 'the status rows stay home');
  for (const text of ['New project','web-app']) assert.ok(tree(d.main).some(n => n.textContent === text), `${text} stays home`);
  d.setPhone(false);
  for (const [node, [parent, index]] of homes) assert.deepEqual(homeOf(node), [parent, index], `${node.textContent} is back in place`);
  assert.equal(tree(d.html).filter(n => n.tagName === '#comment').length, 0, 'no place-holder is left behind');
});

test('Menu opens the drawer over a shade; Close, the shade and Escape each close it and focus returns to Menu', () => {
  const d = dom(), layout = mount(d);
  for (const close of [() => tree(layout.drawer).find(n => n.textContent === MENU_TEXT.close).click(), () => layout.scrim.click(),
    () => d.dispatch(d.body, 'keydown', {key:'Escape'})]) {
    layout.menuButton.focus(); layout.menuButton.click();
    assert.equal(layout.isOpen, true);
    assert.equal(layout.drawer.hidden, false); assert.equal(layout.scrim.hidden, false);
    assert.equal(layout.menuButton.getAttribute('aria-expanded'), 'true');
    assert.equal(layout.drawer.getAttribute('role'), 'dialog'); assert.equal(layout.drawer.getAttribute('aria-modal'), 'true');
    assert.ok(shownIn(d.document.activeElement, layout.drawer), 'focus moves into the drawer');
    assert.equal(d.main.inert, true); assert.equal(d.header.inert, true);
    close();
    assert.equal(layout.isOpen, false); assert.equal(layout.drawer.hidden, true); assert.equal(layout.scrim.hidden, true);
    assert.equal(layout.menuButton.getAttribute('aria-expanded'), 'false');
    assert.equal(d.document.activeElement, layout.menuButton, 'focus returns to Menu');
    assert.equal(d.main.inert, false);
  }
});

test('Tab and Shift+Tab stay inside the open drawer', () => {
  const d = dom(), layout = mount(d);
  layout.open();
  const focusable = tree(layout.drawer).filter(n => ['BUTTON','INPUT','SUMMARY'].includes(n.tagName) && !n.disabled && shownIn(n, layout.drawer));
  const first = focusable[0], last = focusable.at(-1);
  last.focus();
  const forward = d.dispatch(last, 'keydown', {key:'Tab', shiftKey:false});
  assert.equal(forward.defaultPrevented, true); assert.equal(d.document.activeElement, first);
  const back = d.dispatch(first, 'keydown', {key:'Tab', shiftKey:true});
  assert.equal(back.defaultPrevented, true); assert.equal(d.document.activeElement, last);
});

test('a press that goes elsewhere closes the drawer; More works in place', () => {
  const d = dom(), layout = mount(d);
  layout.open(); tree(layout.drawer).find(n => n.textContent === 'More').click();
  assert.equal(layout.isOpen, true, 'More opens in place');
  for (const text of ['Tasks','Fleets','Connectors','All agents']) {
    layout.open(); tree(layout.drawer).find(n => n.textContent === text).click();
    assert.equal(layout.isOpen, false, `${text} closes the drawer`);
  }
});

test('Menu does nothing on a wide screen, and a drawer open when the screen widens closes', () => {
  const d = dom(), layout = mount(d);
  layout.open(); d.setPhone(false);
  assert.equal(layout.isOpen, false); assert.equal(layout.drawer.hidden, true);
  layout.open(); assert.equal(layout.isOpen, false);
});

test('the setup form is never rearranged: while setup takes the view everything stays home', () => {
  for (const d of [dom({setupFocus:'only'}), (() => { const x = dom(); x.html.dataset.workspaceView = 'setup'; return x; })()]) {
    const nav = where(d, 'view-nav'), parent = nav.parentNode, layout = mount(d);
    assert.equal(layout.messenger, false); assert.equal(d.html.dataset.phoneLayout, undefined);
    assert.equal(nav.parentNode, parent); assert.equal(where(d, 'setup-focus').parentNode, d.rail);
  }
});

test('the status rows and the teams list never move: they are pages of their own (the tabs)', () => {
  const d = dom({setupFocus:null}), layout = mount(d);
  assert.equal(where(d, 'setup-focus').parentNode, d.rail, 'no parts shown: the host stays home');
  d.rail.dataset.setupFocus = 'shared'; layout.sync();
  assert.equal(where(d, 'setup-focus').parentNode, d.rail); assert.equal(where(d, 'rail-fleet').parentNode, d.main);
  d.rail.dataset.setupFocus = 'only'; layout.sync();
  assert.equal(where(d, 'setup-focus').parentNode, d.rail, 'the setup form takes the host back');
  assert.equal(layout.messenger, false);
});

test('connected-workspace marks the rail it mounted in, wherever the host sits', async () => {
  const source = await readFile(new URL('../claudlobby/plane/ui/connected-workspace.js', import.meta.url), 'utf8');
  assert.match(source, /rail = mount\.rail \?\? mount\.setupHost\.parentNode/);
  assert.match(source, /mount = \{document,element,rail,setupHost,/);
});

test('a reconnect card stays above the chat, with or without the reconnect mark', () => {
  const d = dom({reconnect:true}), layout = mount(d);
  assert.equal(where(d, 'rail-fleet').parentNode, d.main);
  delete where(d, 'owner-session').dataset.reconnectRequired; layout.sync();
  assert.equal(where(d, 'rail-fleet').parentNode, d.main);
});

test('a waiting request is one bar pinned above the messages, and its own button still answers', () => {
  const d = dom(), layout = mount(d);
  assert.equal(d.asks.parentNode, layout.pins);
  assert.equal(layout.pins.hidden, false);
  assert.ok(d.rail.children.indexOf(layout.pins) < d.rail.children.indexOf(d.channel), 'above the messages');
  let pressed = 0; where(d, 'part-requests-banner').addEventListener('click', () => pressed++);
  where(d, 'part-requests-banner').click(); assert.equal(pressed, 1);
  d.asks.hidden = true; layout.sync(); assert.equal(layout.pins.hidden, true, 'no request: no bar');
  d.setPhone(false); assert.equal(d.asks.parentNode.className, 'workspace-parts', 'wide: back at the head of the parts');
});

test('the bar says the bots\' status in words, and names Claude when it is not linked', () => {
  const d = dom(), layout = mount(d);
  const status = tree(d.heading).find(n => n.className === 'room-status');
  assert.equal(status.hidden, false); assert.equal(tree(status).at(-1).textContent, 'Running'); assert.equal(status.dataset.tone, 'ok');
  tree(d.host).find(n => n.dataset.part === 'provider').dataset.state = 'not_linked'; layout.sync();
  assert.equal(tree(status).at(-1).textContent, MENU_TEXT.claude); assert.equal(status.dataset.tone, 'attention');
  assert.equal(d.heading.children.at(-1).getAttribute('aria-controls'), 'phone-menu', 'Menu is last in the bar, top right');
  assert.equal(tree(d.heading.children.at(-1)).find(n => n.className === 'phone-menu-label').textContent, 'Menu');
});

test('Jump to latest is only for a reader who scrolled up', () => {
  const d = dom(); mount(d);
  assert.equal(d.rail.dataset.atLatest, 'true');
  d.channel.scrollTop = 0; d.dispatch(d.channel, 'scroll');
  assert.equal(d.rail.dataset.atLatest, 'false');
});

test('the recipient is one line, To: lead ▾, and a tap on a choice closes the choices', () => {
  const d = dom(), layout = mount(d);
  const toggle = where(d, 'work-recipient-toggle');
  assert.equal(toggle.children[0].textContent, 'To: lead');
  assert.equal(toggle.getAttribute('aria-expanded'), 'false');
  toggle.click();
  assert.equal(layout.picking, true); assert.ok(d.picker.classList.contains('phone-picking'));
  assert.equal(d.document.activeElement.value, 'lead', 'focus goes to the chosen name');
  const engineer = tree(d.choices).find(n => n.value === 'engineer');
  for (const input of tree(d.choices).filter(n => n.tagName === 'INPUT')) input.checked = input === engineer;
  d.dispatch(engineer, 'change'); d.dispatch(engineer, 'click', {detail:1});
  assert.equal(layout.picking, false); assert.equal(toggle.children[0].textContent, 'To: engineer');
  assert.equal(d.document.activeElement, toggle);
  toggle.click(); d.dispatch(d.body, 'keydown', {key:'Escape'});
  assert.equal(layout.picking, false, 'Escape closes the choices first');
  d.picker.disabled = true; layout.sync(); assert.equal(toggle.disabled, true);
});

test('dispose puts every control back and removes what it added', () => {
  const d = dom(), nav = where(d, 'view-nav'), [parent, index] = homeOf(nav), layout = mount(d);
  layout.open(); layout.dispose();
  assert.deepEqual(homeOf(nav), [parent, index]);
  assert.equal(d.html.dataset.phoneLayout, undefined);
  for (const id of ['phone-menu','phone-menu-button','room-pins','work-recipient-toggle']) assert.equal(where(d, id), null);
});

test('the stylesheet keys the phone layout to the mark, keeps 44px targets and says status in words', async () => {
  const css = await readFile(new URL('../claudlobby/plane/ui/workspace.css', import.meta.url), 'utf8');
  assert.match(css, /html\[data-phone-layout="messenger"\] \.plane-workspace > header \{ display:none; \}/);
  assert.match(css, /html\[data-phone-layout="messenger"\] \.plane-workspace \.phone-menu-button \{[^}]*width:44px; height:44px;/);
  assert.match(css, /#rail-channel\[data-at-latest="true"\] \.room-latest/);
  assert.match(css, /height:var\(--phone-viewport-height,100dvh\)/);
  assert.doesNotMatch(css, /env\(/); // the connected release does not admit env(); without viewport-fit=cover the insets are zero
  const parts = await readFile(new URL('../claudlobby/plane/ui/workspace-parts.js', import.meta.url), 'utf8');
  assert.match(parts, /root\.append\(projects\.build\(document\)\)/);
  assert.doesNotMatch(parts, /rows\.bots\.row\.append\(projects/);
  const layout = await readFile(new URL('../claudlobby/plane/ui/phone-layout.js', import.meta.url), 'utf8');
  assert.doesNotMatch(layout, /innerHTML/, 'built with createElement and textContent only');
});

// Review fixes: nothing of a cleared view survives in the drawer, hidden parts hide the bar, the floated chat is a
// dialog, leaving presses close before they run, focus is kept, the phone's visible area, and one sync a frame.
const mainControls = ['search','room-focus','room-options','team-settings','room-history-view','rail-fleet','setup-focus'];
const navHome = d => d.header;
function wipe(d) { const notice = d.el('p', {text:'Open your workspace again.'}); d.main.replaceChildren(notice); return notice; }
const leftovers = layout => tree(layout.drawer).filter(n => n.parentNode?.dataset?.section);

test('an account change empties the drawer and the pinned bar with the main area (with the clear event)', () => {
  const d = dom(), layout = mount(d), controls = mainControls.map(id => where(d, id));
  layout.open();
  assert.ok(leftovers(layout).length > 0); assert.equal(d.asks.parentNode, layout.pins);
  d.dispatch(d.html, RELEASE_EVENT); wipe(d);
  assert.equal(layout.released, true); assert.equal(layout.isOpen, false); assert.equal(d.html.dataset.phoneLayout, undefined);
  assert.deepEqual(leftovers(layout).map(n => n.id || n.textContent), [], 'the drawer holds nothing');
  assert.equal(layout.pins.children.length, 0, 'the pinned place holds nothing');
  for (const [i, node] of controls.entries()) assert.equal(node.isConnected, false, `${mainControls[i]} left with the old view`);
  assert.equal(where(d, 'view-nav').parentNode, d.header, 'the view buttons are back in the header');
  layout.sync(); d.setPhone(false); d.setPhone(true);
  assert.deepEqual(leftovers(layout), [], 'and the layout never moves anything again');
});

test('an emptied main area is noticed without the event, on the next sync', () => {
  const d = dom(), layout = mount(d), controls = mainControls.map(id => where(d, id));
  layout.open(); wipe(d); layout.sync();
  assert.equal(layout.released, true); assert.equal(layout.isOpen, false);
  assert.deepEqual(leftovers(layout), []); assert.equal(layout.pins.children.length, 0);
  for (const [i, node] of controls.entries()) assert.equal(node.isConnected, false, `${mainControls[i]} is gone`);
  assert.equal(tree(d.html).filter(n => n.tagName === '#comment').length, 0);
});

test('a control whose home was drawn again leaves with the old home, and the new one is moved instead', () => {
  const d = dom(), layout = mount(d), old = where(d, 'view-nav');
  // The header is drawn again: the place-holder goes, and a new tab row comes.
  for (const marker of navHome(d).children.filter(n => n.tagName === '#COMMENT')) marker.remove();
  const fresh = d.el('nav', {parent:navHome(d)}); fresh.id = 'view-nav';
  layout.sync();
  assert.equal(old.isConnected, false); assert.equal(fresh.parentNode.dataset.section, 'views');
});

test('a computer no longer shown takes its pinned bar with it, even if the bar itself is not hidden', () => {
  const d = dom(), layout = mount(d);
  assert.equal(layout.pins.hidden, false);
  tree(d.host).find(n => n.className === 'workspace-parts').hidden = true; layout.sync();
  assert.equal(layout.pins.hidden, true);
});

test('Tab counts links and anything with a tab stop, and skips disabled, hidden and tabindex=-1', () => {
  const d = dom(), fleet = where(d, 'view-nav');
  const link = d.el('a', {text:'Help', parent:fleet}); link.setAttribute('href', '#help');
  const editable = d.el('div', {parent:fleet}); editable.setAttribute('tabindex', '0');
  d.el('button', {text:'Off', disabled:true, parent:fleet}); d.el('a', {text:'No href', parent:fleet});
  const skipped = d.el('span', {parent:fleet}); skipped.setAttribute('tabindex', '-1');
  d.el('input', {type:'hidden', parent:fleet}); d.el('button', {text:'Hidden', hidden:true, parent:fleet});
  const layout = mount(d); layout.open();
  editable.focus();
  assert.equal(d.dispatch(editable, 'keydown', {key:'Tab'}).defaultPrevented, true, 'the last stop wraps');
  link.focus(); assert.equal(d.dispatch(link, 'keydown', {key:'Tab'}).defaultPrevented, false, 'a link is a stop before the end');
});

test('a press that goes elsewhere closes the drawer before its own handler runs, so a dialog it opens keeps focus', () => {
  const d = dom(), layout = mount(d), dialog = d.el('dialog', {parent:d.body});
  let openWhenRun = null;
  const fleets = tree(d.nav).find(n => n.dataset.tab === 'fleets');
  fleets.addEventListener('click', () => { openWhenRun = layout.isOpen; dialog.open = true; dialog.focus(); });
  layout.menuButton.focus(); layout.open(); fleets.click();
  assert.equal(openWhenRun, false, 'closed before the handler'); assert.equal(d.document.activeElement, dialog, 'the dialog keeps focus');
  dialog.open = false;
  layout.menuButton.focus(); layout.open(); tree(layout.drawer).find(n => n.textContent === 'Tasks').click();
  assert.equal(layout.isOpen, false); assert.equal(d.document.activeElement, layout.menuButton, 'with no dialog, focus is back on Menu');
});

test('moving the request bar keeps focus on the control that had it', () => {
  const d = dom(), layout = mount(d), banner = where(d, 'part-requests-banner');
  banner.focus(); d.setPhone(false);
  assert.equal(d.asks.parentNode.className, 'workspace-parts'); assert.equal(d.document.activeElement, banner);
  d.setPhone(true);
  assert.equal(d.asks.parentNode, layout.pins); assert.equal(d.document.activeElement, banner);
});

test('the page follows the phone\'s visible area (height and offset) and dispose clears both', () => {
  const d = dom(), listeners = {};
  d.window.visualViewport = {height:500.4, offsetTop:0, addEventListener:(t, fn) => { listeners[t] = fn; },
    removeEventListener:t => { delete listeners[t]; }};
  const layout = mount(d);
  assert.equal(d.html.style['--phone-viewport-height'], '500px'); assert.equal(d.html.style['--phone-viewport-top'], '0px');
  Object.assign(d.window.visualViewport, {height:320, offsetTop:180}); listeners.scroll();
  assert.equal(d.html.style['--phone-viewport-top'], '180px', 'a scroll under the keyboard moves the page with it');
  d.window.visualViewport.height = 300; listeners.resize(); assert.equal(d.html.style['--phone-viewport-height'], '300px');
  layout.dispose();
  assert.equal(d.html.style['--phone-viewport-height'], undefined); assert.equal(d.html.style['--phone-viewport-top'], undefined);
  assert.deepEqual(Object.keys(listeners), []);
});

test('a burst of page changes is one sync in the next frame', () => {
  const d = dom(), frames = [], observers = [];
  class Observer { constructor(fn) { this.fn = fn; observers.push(this); } observe() {} disconnect() { this.off = true; } }
  const layout = mount(d, {MutationObserver:Observer, requestFrame:fn => frames.push(fn), cancelFrame() {}});
  d.rail.dataset.setupFocus = 'only';
  for (let i = 0; i < 5; i++) observers[i % observers.length].fn([]);
  assert.equal(frames.length, 1, 'one frame asked for');
  assert.equal(layout.messenger, true, 'nothing ran yet'); frames.shift()();
  assert.equal(layout.messenger, false, 'the frame ran the sync');
  observers[0].fn([]); assert.equal(frames.length, 1, 'the next change asks again');
});

test('connected-workspace sends the clear event before it empties the main area', async () => {
  const source = await readFile(new URL('../claudlobby/plane/ui/connected-workspace.js', import.meta.url), 'utf8');
  const send = source.indexOf(`new view.Event('${RELEASE_EVENT}')`), wipe = source.indexOf(`querySelector('main')?.replaceChildren(mount.element)`);
  assert.ok(send > 0 && wipe > send, 'the event goes first');
  const app = await readFile(new URL('../claudlobby/plane/ui/app.js', import.meta.url), 'utf8');
  assert.match(app, /try \{ mountPhoneLayout\(\{ document \}\); \} catch/);
  const css = await readFile(new URL('../claudlobby/plane/ui/workspace.css', import.meta.url), 'utf8');
  assert.match(css, /top:var\(--phone-viewport-top,0px\)/);
});

// The workspace's tabs (mountWorkspaceTabs): Rooms is the chat alone, and each other part of the workspace a page.
const memory = (initial = {}) => { const data = new Map(Object.entries(initial));
  return {getItem:k => data.get(k) ?? null, setItem:(k, v) => data.set(k, String(v)), data}; };
const tabsOf = (d, extra = {}) => mountWorkspaceTabs({document:d.document, window:d.window, MutationObserver:null, storage:memory(), ...extra});
const tabButton = (d, name) => tree(d.nav).find(n => n.dataset.tab === name);
const current = d => tree(d.nav).filter(n => n.getAttribute('aria-current') === 'page').map(n => n.dataset.tab);

test('the tabs: Rooms, Tasks, Fleets, Hosts, Projects, Bots and Connectors, one marked current, kept for the visit', () => {
  assert.deepEqual(TABS, ['rooms','tasks','fleets','hosts','projects','bots','connectors']);
  const d = dom(), storage = memory(), tabs = tabsOf(d, {storage});
  assert.equal(d.html.dataset.workspaceTab, 'rooms'); assert.deepEqual(current(d), ['rooms']);
  assert.equal(where(d, 'tab-page').hidden, true, 'Rooms has no page heading: it is the chat');
  for (const name of ['fleets','hosts','projects','bots','connectors']) {
    tabButton(d, name).click();
    assert.equal(d.html.dataset.workspaceTab, name); assert.deepEqual(current(d), [name]);
    assert.ok(tabButton(d, name).classList.contains('on'));
    assert.equal(storage.getItem(TAB_KEY), name);
    assert.equal(where(d, 'tab-page').hidden, false); assert.equal(d.html.dataset.workspacePage, '');
    assert.equal(where(d, 'tab-page-title').textContent, PAGE_TEXT[name].title);
    assert.equal(where(d, 'tab-page-lede').textContent, PAGE_TEXT[name].lede);
  }
  tabButton(d, 'rooms').click();
  assert.equal(d.html.dataset.workspaceTab, 'rooms'); assert.equal(where(d, 'tab-page').hidden, true);
  assert.equal(d.html.dataset.workspacePage, undefined, 'Rooms is not a page');
  // No plumbing words on a page.
  for (const text of Object.values(PAGE_TEXT).flatMap(Object.values)) assert.doesNotMatch(text, /inspection|socket|grant|tailscale|host\b/i);
  tabs.dispose();
  assert.equal(d.html.dataset.workspaceTab, undefined); assert.equal(where(d, 'room-team-switch'), null);
});

test('onTab hears each change of the tab shown, a saved tab restored included, and nothing more', () => {
  const d = dom(), heard = [];
  tabsOf(d, {storage:memory({[TAB_KEY]:'bots'}), onTab:tab => heard.push(tab)});
  assert.deepEqual(heard, ['bots'], 'the restored tab is heard once');
  tabButton(d, 'bots').click(); tabButton(d, 'hosts').click(); tabButton(d, 'rooms').click();
  assert.deepEqual(heard, ['bots','hosts','rooms']);
  const quiet = dom(); tabsOf(quiet, {onTab:() => { throw new Error('a listener that fails'); }});
  tabButton(quiet, 'bots').click();
  assert.equal(quiet.html.dataset.workspaceTab, 'bots', 'a failing listener never stops the tabs');
});

test('a page with nothing to show says so in one line', () => {
  const d = dom(); tabsOf(d);
  tabButton(d, 'projects').click();
  assert.equal(where(d, 'tab-page-empty').hidden, true, 'the computer\'s projects block is shown');
  tree(d.host).find(n => n.className === 'part-projects').hidden = true; tabButton(d, 'projects').click();
  assert.equal(where(d, 'tab-page-empty').hidden, false); assert.equal(where(d, 'tab-page-empty').textContent, PAGE_TEXT.projects.empty);
  where(d, 'fleet').replaceChildren(); tabButton(d, 'bots').click();
  assert.equal(where(d, 'tab-page-empty').textContent, PAGE_TEXT.bots.empty);
});

test('Rooms and Tasks follow the view app.js draws, and a saved tab comes back on the next load', () => {
  const d = dom(), storage = memory(); const tabs = tabsOf(d, {storage});
  // app.js switched to Tasks by itself (Open team in All agents, say).
  d.body.classList.toggle('rooms-view', false); where(d, 'rail-right').hidden = false; tabs.sync();
  assert.equal(tabs.tab, 'tasks'); assert.deepEqual(current(d), ['tasks']);
  // A view of More's: no tab is current, and its own layout stays.
  where(d, 'rail-right').hidden = true; tabs.sync();
  assert.equal(d.html.dataset.workspaceTab, undefined); assert.deepEqual(current(d), []);
  tabs.dispose();
  const again = dom(); tabsOf(again, {storage:memory({[TAB_KEY]:'hosts'})});
  assert.equal(again.html.dataset.workspaceTab, 'hosts'); assert.equal(where(again, 'computers-details').open, true, 'Hosts opens Computers & status');
  const tasks = dom(); let pressed = 0; tabButton(tasks, 'tasks').addEventListener('click', () => pressed++);
  tabsOf(tasks, {storage:memory({[TAB_KEY]:'tasks'})}); assert.equal(pressed, 1, 'Tasks is app.js\'s view, so its own press draws it');
  const junk = dom(); tabsOf(junk, {storage:memory({[TAB_KEY]:'settings'})}); assert.equal(junk.html.dataset.workspaceTab, 'rooms');
});

test('the team name ▾ opens a menu of the teams in place; a team chosen there is picked and the view stays', () => {
  const d = dom(), tabs = tabsOf(d), switcher = where(d, 'room-team-switch'), list = where(d, 'fleet-tabs');
  d.tab.className = 'pill ghost on'; d.tab.textContent = 'web-app 3 recorded'; d.tab.dataset.label = 'web-app';
  const docs = d.el('button', {text:'Docs 0 recorded', parent:list}); docs.dataset.fleet = 'docs'; docs.dataset.label = 'Docs';
  d.el('button', {text:'All teams', parent:list}).dataset.fleet = 'all';
  let picked = 0; docs.addEventListener('click', () => picked++); // app.js's own press picks the team
  assert.equal(switcher.hidden, false); assert.equal(switcher.parentNode.className, 'room-title-group');
  assert.equal(switcher.getAttribute('aria-label'), SWITCH_TEXT); assert.equal(switcher.textContent, '▾');
  assert.equal(switcher.getAttribute('aria-haspopup'), 'menu'); assert.equal(switcher.getAttribute('aria-expanded'), 'false');
  switcher.click();
  const menu = tabs.menu, items = [...menu.children];
  assert.equal(tabs.menuOpen, true); assert.equal(menu.hidden, false); assert.equal(switcher.getAttribute('aria-expanded'), 'true');
  assert.equal(menu.parentNode, switcher.parentNode, 'in place, beside the name'); assert.equal(tabs.tab, 'rooms', 'no jump to Fleets');
  assert.deepEqual(items.map(i => i.textContent), ['web-app', 'Docs'], 'the teams by name, without counts or All teams');
  assert.deepEqual(items.map(i => i.getAttribute('aria-checked')), ['true', 'false']);
  assert.equal(d.document.activeElement, items[0], 'focus on the current team');
  d.dispatch(items[0], 'keydown', {key:'ArrowDown'}); assert.equal(d.document.activeElement, items[1]);
  d.dispatch(items[1], 'keydown', {key:'ArrowDown'}); assert.equal(d.document.activeElement, items[0], 'and round');
  d.dispatch(items[0], 'keydown', {key:'End'}); assert.equal(d.document.activeElement, items[1]);
  items[1].click();
  assert.equal(picked, 1, 'the teams list\'s own press'); assert.equal(tabs.tab, 'rooms', 'stays in Rooms');
  assert.equal(tabs.menuOpen, false); assert.equal(menu.hidden, true); assert.equal(menu.children.length, 0);
  assert.equal(d.document.activeElement, switcher, 'focus back on ▾');
  switcher.click(); d.dispatch(d.document.activeElement, 'keydown', {key:'Escape'});
  assert.equal(tabs.menuOpen, false, 'Escape closes it'); assert.equal(d.document.activeElement, switcher);
  switcher.click(); d.dispatch(d.channel, 'pointerdown'); assert.equal(tabs.menuOpen, false, 'a press elsewhere closes it');
  switcher.click(); switcher.click(); assert.equal(tabs.menuOpen, false, '▾ again closes it');
  // On a page, a team from ▾ keeps the page. Fleets lists the teams itself, so ▾ stands down there, and a team chosen
  // on it goes back to the tab shown before it.
  tabButton(d, 'projects').click(); switcher.click(); tabs.menu.children[1].click();
  assert.equal(tabs.tab, 'projects'); assert.equal(picked, 2);
  switcher.click(); tabButton(d, 'fleets').click();
  assert.equal(switcher.hidden, true); assert.equal(tabs.menuOpen, false, 'a tab press closes it');
  d.tab.click(); assert.equal(tabs.tab, 'projects'); assert.equal(switcher.hidden, false);
  switcher.click(); list.replaceChildren(); tabs.sync();
  assert.equal(switcher.hidden, true, 'no team: no ▾'); assert.equal(tabs.menuOpen, false);
});

test('the ▾ menu never lists a hidden team, even while Fleets shows hidden teams', () => {
  const d = dom(), tabs = tabsOf(d), switcher = where(d, 'room-team-switch'), list = where(d, 'fleet-tabs');
  d.tab.className = 'pill ghost on'; d.tab.dataset.label = 'web-app';
  const quiet = d.el('button', {text:'Quiet 0 recorded', parent:list}); quiet.dataset.fleet = 'quiet'; quiet.dataset.label = 'Quiet';
  quiet.dataset.teamHidden = 'true'; // app.js marks a hidden team's button whether or not "Show hidden teams" is on
  d.el('button', {text:'Docs 0 recorded', parent:list}).dataset.fleet = 'docs';
  switcher.click();
  assert.deepEqual([...tabs.menu.children].map(i => i.textContent), ['web-app', 'docs']);
  // app.js leaves the mark off the selected team (it stays visible in Fleets), so the menu still shows which team is current.
  delete quiet.dataset.teamHidden; quiet.className = 'pill ghost on'; d.tab.className = 'pill ghost';
  switcher.click(); // closes the menu; the next press draws it again
  switcher.click(); assert.equal([...tabs.menu.children].find(i => i.textContent === 'Quiet').getAttribute('aria-checked'), 'true');
});

test('Bots opens its list, and a bot chosen there opens Rooms where its details are', () => {
  const d = dom(), tabs = tabsOf(d);
  tabButton(d, 'bots').click(); assert.equal(d.bots.open, true);
  d.bot.click(); assert.equal(tabs.tab, 'rooms');
});

test('the setup form, first-team setup and a cleared view have no tabs', () => {
  for (const d of [dom({setupFocus:'only'}), (() => { const x = dom(); x.html.dataset.workspaceView = 'setup'; return x; })()]) {
    tabsOf(d); assert.equal(d.html.dataset.workspaceTab, undefined); assert.equal(where(d, 'tab-page').hidden, true);
  }
  const d = dom(), tabs = tabsOf(d); tabButton(d, 'hosts').click();
  d.dispatch(d.html, RELEASE_EVENT);
  assert.equal(tabs.released, true); assert.equal(d.html.dataset.workspaceTab, undefined); assert.equal(where(d, 'room-team-switch').hidden, true);
  tabButton(d, 'bots').click(); assert.equal(d.html.dataset.workspaceTab, undefined, 'and never again');
});

test('with tabs, the request bar is pinned above the messages on a wide screen too', () => {
  const d = dom(); d.setPhone(false); tabsOf(d); const layout = mount(d);
  assert.equal(d.asks.parentNode, layout.pins); assert.equal(layout.pins.hidden, false);
});

test('the stylesheet shows each tab its own part, keeps the bar and the message box, and the drawer holds the tabs', async () => {
  const css = (await readFile(new URL('../claudlobby/plane/ui/workspace.css', import.meta.url), 'utf8')).replace(/\s+/g, ' ');
  for (const name of TABS) assert.match(css, new RegExp(`\\[data-workspace-tab="${name}"\\]`), name);
  assert.match(css, /:root\[data-workspace-page\] #rail-channel > :not/, 'the five pages share one mark');
  // A page keeps the bar (with Menu on a phone) and its heading; Rooms keeps the message box at the bottom.
  assert.match(css, /#rail-channel > :not\(#setup-focus, #tab-page, \.room-heading\), [^{]*\.room-heading > :not\(\.room-title-group, \.room-status, \.phone-menu-button\) \{ display:none !important; \}/);
  assert.match(css, /:root\[data-workspace-tab="rooms"\] \.plane-workspace\.rooms-view #work-loop \{ flex:none;/);
  assert.match(css, /:root\[data-workspace-tab="connectors"\] #setup-focus \.parts-list > :not\(\[data-part="provider"\]\)/);
  assert.doesNotMatch(css, /\.phone-menu #rail-fleet|\.phone-menu \.setup-focus/, 'the drawer no longer holds the parts or the teams');
  const index = await readFile(new URL('../claudlobby/plane/ui/index.html', import.meta.url), 'utf8');
  assert.deepEqual([...index.matchAll(/id="tab-(?!page)([a-z]+)"/g)].map(m => m[1]), TABS);
  assert.match(index, /<span class="room-options-arrow"> ▾<\/span>/);
  assert.match(index, /<section id="tab-page" aria-labelledby="tab-page-title" hidden>/);
});

test('on load, each tab takes its name from its id, and Filter\'s ▾ is hidden from screen readers', () => {
  const d = dom();
  assert.deepEqual(tree(d.nav).filter(n => n.dataset.tab).map(n => [n.id, n.dataset.tab]), TABS.map(name => [`tab-${name}`, name]));
  assert.equal(tree(where(d, 'room-options')).find(n => n.className === 'room-options-arrow').getAttribute('aria-hidden'), 'true');
  markViewControls(d.document); assert.equal(tree(d.nav).filter(n => n.dataset.tab).length, TABS.length, 'again changes nothing');
});

test('app.js marks the view\'s controls before anything reads the tabs', async () => {
  const app = await readFile(new URL('../claudlobby/plane/ui/app.js', import.meta.url), 'utf8');
  const marked = app.indexOf('markViewControls(document)');
  assert.ok(marked > 0);
  for (const reader of ['mountSessionControls(', 'mountWorkspaceTabs(', 'function setView(']) assert.ok(marked < app.indexOf(reader), reader);
});

test('app.js takes a handed-over team start to Rooms in place, by the Rooms tab itself (no reload)', async () => {
  const app = await readFile(new URL('../claudlobby/plane/ui/app.js', import.meta.url), 'utf8');
  const handed = app.slice(app.indexOf('onTeamHanded()'));
  assert.ok(app.indexOf('onTeamHanded()') > app.indexOf('mountSessionControls('));
  assert.match(handed.split('\n')[0], /\$\("tab-rooms"\)[^\n]*rooms\.click\(\)/);
  assert.doesNotMatch(handed.split('\n')[0], /location|reload/);
});

test('while the computer asks for attention, Menu says Check, since the Hosts tab is behind it on a phone', () => {
  const d = dom(), hosts = tabButton(d, 'hosts'), mark = d.el('span', {cls:'tab-attention', text:' · Check', hidden:true, parent:hosts});
  const layout = mount(d), check = tree(layout.menuButton).find(n => n.className === 'phone-menu-check');
  const label = () => tree(layout.menuButton).find(n => n.className === 'phone-menu-label').textContent;
  assert.equal(check.hidden, true); assert.equal(label(), 'Menu');
  mark.hidden = false; layout.sync();
  assert.equal(check.hidden, false); assert.equal(check.textContent, MENU_TEXT.check); assert.equal(label(), 'Menu · Check');
  mark.hidden = true; layout.sync(); assert.equal(check.hidden, true); assert.equal(label(), 'Menu');
});

test('a saved tab the view left out is not restored', () => {
  const d = dom(); tabButton(d, 'tasks').hidden = true; let pressed = 0; tabButton(d, 'tasks').addEventListener('click', () => pressed++);
  tabsOf(d, {storage:memory({[TAB_KEY]:'tasks'})});
  assert.equal(pressed, 0); assert.equal(d.html.dataset.workspaceTab, 'rooms');
});

// Before a team (connected-workspace.js marks data-setup-focus="start": a started computer whose parts say no team yet),
// the workspace has its tabs too. Rooms and Tasks are plain pages, Bots holds the starter team, Connectors Claude's row.
function beforeTeam(d, {linked = false} = {}) {
  d.rail.dataset.setupFocus = 'start'; d.main.dataset.teams = '0';
  d.tab.remove(); d.bot.remove(); // no team, so no teams list and no roster
  d.asks.remove(); tree(d.host).find(n => n.className === 'part-projects').hidden = true;
  const row = part => tree(d.host).find(n => n.dataset?.part === part);
  row('provider').dataset.state = linked ? 'linked' : 'not_linked'; row('bots').dataset.state = 'starter';
  d.el('div', {cls:'part-team-start', parent:row('bots')});
  return {provider:row('provider'), bots:row('bots')};
}
const pageGo = d => tree(where(d, 'tab-page')).find(n => n.id === 'tab-page-go');

test('before a team the tabs show and open on Connectors while Claude is not linked, even over a saved tab', () => {
  const d = dom(); beforeTeam(d);
  const storage = memory({[TAB_KEY]:'bots'}), tabs = tabsOf(d, {storage});
  assert.equal(tabs.tab, 'connectors'); assert.equal(storage.getItem(TAB_KEY), 'bots', 'an automatic choice is not kept for the visit'); assert.equal(d.html.dataset.workspaceTab, 'connectors'); assert.deepEqual(current(d), ['connectors']);
  assert.equal(where(d, 'tab-page-title').textContent, PAGE_TEXT.connectors.title);
  assert.equal(where(d, 'tab-page-empty').hidden, true, 'Claude\'s row is the page');
  // Linked already: the visit's own tab, as with a team.
  const linked = dom(); beforeTeam(linked, {linked:true});
  assert.equal(tabsOf(linked, {storage:memory({[TAB_KEY]:'bots'})}).tab, 'bots');
});

test('before a team Rooms is one plain line with one button to the next step, and Tasks one plain line', () => {
  const d = dom(); const {provider} = beforeTeam(d); const tabs = tabsOf(d);
  tabButton(d, 'rooms').click();
  assert.equal(d.html.dataset.workspaceTab, 'rooms'); assert.equal(d.html.dataset.workspacePage, '', 'a page: the chat\'s parts stay away');
  assert.equal(where(d, 'tab-page').hidden, false); assert.equal(where(d, 'tab-page-title').textContent, 'Rooms');
  assert.equal(where(d, 'tab-page-lede').hidden, true);
  assert.equal(where(d, 'tab-page-empty').textContent, START_TEXT.rooms); assert.equal(START_TEXT.rooms, 'Your team’s chat starts here once Claude is linked.');
  assert.equal(pageGo(d).hidden, false); assert.equal(pageGo(d).textContent, START_TEXT.toConnectors);
  pageGo(d).click(); assert.equal(tabs.tab, 'connectors');
  assert.equal(d.document.activeElement, where(d, 'tab-page-title'), 'focus goes to the page it opened, not the hidden button');
  // Claude linked: the next step is the team's start, on Bots.
  provider.dataset.state = 'linked'; tabButton(d, 'rooms').click();
  assert.equal(where(d, 'tab-page-empty').textContent, START_TEXT.roomsLinked); assert.equal(pageGo(d).textContent, START_TEXT.toBots);
  pageGo(d).click(); assert.equal(tabs.tab, 'bots');
  tabButton(d, 'tasks').click();
  assert.equal(d.html.dataset.workspacePage, ''); assert.equal(where(d, 'tab-page-title').textContent, 'Tasks');
  assert.equal(where(d, 'tab-page-empty').textContent, START_TEXT.tasks); assert.equal(pageGo(d).hidden, true, 'one button, in Rooms only');
  for (const text of Object.values(START_TEXT)) assert.doesNotMatch(text, /inspection|socket|grant|tailscale|host\b|connect(?:ing|ion)/i);
});

test('while a team start is under way Rooms says the team is starting and that the lead will say hello there, with no button', () => {
  const d = dom(); const {provider, bots} = beforeTeam(d, {linked:true}); tabsOf(d);
  for (const state of ['planning', 'launching']) {
    bots.dataset.state = state; tabButton(d, 'rooms').click();
    assert.equal(where(d, 'tab-page-title').textContent, 'Rooms', state);
    assert.equal(where(d, 'tab-page-empty').textContent, START_TEXT.roomsStarting, state);
    assert.equal(pageGo(d).hidden, true, state + ': nothing to press while it starts');
  }
  assert.equal(START_TEXT.roomsStarting, 'Starting your team… This can take a few minutes. Your lead will say hello here and ask what to work on.');
  bots.dataset.state = 'starter'; provider.dataset.state = 'linked'; tabButton(d, 'rooms').click();
  assert.equal(where(d, 'tab-page-empty').textContent, START_TEXT.roomsLinked, 'not started: the next step again');
  assert.equal(pageGo(d).hidden, false);
});

test('before a team Bots shows the starter team, Hosts the computer, and Fleets and Projects their plain lines', () => {
  const d = dom(); beforeTeam(d); tabsOf(d);
  tabButton(d, 'bots').click();
  assert.equal(where(d, 'tab-page-title').textContent, 'Bots'); assert.equal(where(d, 'tab-page-lede').hidden, true, 'no second line above the starter team');
  assert.equal(where(d, 'tab-page-empty').hidden, true, 'the starter team is shown');
  tabButton(d, 'hosts').click(); assert.equal(where(d, 'tab-page-empty').hidden, true);
  for (const name of ['fleets', 'projects']) {
    tabButton(d, name).click();
    assert.equal(where(d, 'tab-page-empty').hidden, false, name); assert.equal(where(d, 'tab-page-empty').textContent, PAGE_TEXT[name].empty, name);
  }
  assert.equal(pageGo(d).hidden, true);
});

test('on the Bots page the starter-team card drops its own "Bots" heading under the page title', async () => {
  const css = (await readFile(new URL('../claudlobby/plane/ui/workspace.css', import.meta.url), 'utf8')).replace(/\s+/g, ' ');
  assert.match(css, /:root\[data-workspace-tab="bots"\] [^{]*\.part\[data-part="bots"\] \.part-name \{ display:none; \}/);
  assert.equal(PAGE_TEXT.bots.title, 'Bots'); assert.equal(START_TEXT.bots, undefined, 'no second line over the starter team');
});

test('the tabs come as the computer\'s parts say no team yet, open Connectors once, and keep the person\'s choice after', () => {
  const d = dom({setupFocus:'only'}), tabs = tabsOf(d);
  assert.equal(d.html.dataset.workspaceTab, undefined, 'the setup guide has no tabs');
  beforeTeam(d); tabs.sync();
  assert.equal(d.html.dataset.workspaceTab, 'connectors');
  tabButton(d, 'bots').click(); tabs.sync(); assert.equal(tabs.tab, 'bots', 'no second jump');
  // A tab the person chose before the parts read answered is kept.
  const early = dom({setupFocus:'only'}), mine = tabsOf(early);
  early.rail.dataset.setupFocus = 'shared'; tabButton(early, 'hosts').click();
  beforeTeam(early); mine.sync(); assert.equal(mine.tab, 'hosts');
  // The team started: Rooms is the chat again.
  d.rail.dataset.setupFocus = 'shared'; tabButton(d, 'rooms').click();
  assert.equal(d.html.dataset.workspacePage, undefined); assert.equal(where(d, 'tab-page').hidden, true); assert.equal(pageGo(d).hidden, true);
});

test('before a team the phone layout is the messenger, its bar saying Claude is not linked', () => {
  const d = dom(); beforeTeam(d); tabsOf(d); const layout = mount(d);
  assert.equal(layout.messenger, true);
  assert.equal(tree(d.heading).find(n => n.className === 'room-status-word').textContent, MENU_TEXT.claude);
});

test('the stylesheet lays out the tabs before a team: the starter team on Bots, the computer alone on Hosts', async () => {
  const css = (await readFile(new URL('../claudlobby/plane/ui/workspace.css', import.meta.url), 'utf8')).replace(/\s+/g, ' ');
  assert.match(css, /:root\[data-workspace-tab="bots"\] #rail-channel\[data-setup-focus="start"\] > #setup-focus \{ display:block !important; \}/);
  assert.match(css, /:root\[data-workspace-tab="bots"\] #rail-channel\[data-setup-focus="start"\] #setup-focus \.parts-list > :not\(\[data-part="bots"\]\)/);
  assert.match(css, /:root\[data-workspace-tab="hosts"\] #rail-channel\[data-setup-focus="start"\] #setup-focus \.part\[data-part="bots"\]/);
});
