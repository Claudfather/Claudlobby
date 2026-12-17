// The workspace's layout: its tabs (mountWorkspaceTabs, below), and the workspace on a phone (mountPhoneLayout).
// Presentation only: nothing here reads, sends, answers or decides anything. It shows and moves the view's own controls
// (never copies them, so every handler and safety check stays theirs) and puts each one back exactly where it was.
// Below PHONE_QUERY the chat is the view, as in a messenger: a slim bar (the team's name, one status word and Menu),
// the messages filling the height, and the composer at the bottom. Menu opens a drawer on the right that holds the
// workspace's tabs (with More); the chat's own filters stay on it, under the bar. A request waiting for the person is
// one bar pinned above the messages, on a phone and wherever the workspace has its tabs; its own list and buttons
// answer it. Wider, where the workspace has no tabs (they failed to mount), the page keeps its plain layout.
// The setup form is never rearranged: while the computer's setup takes the view, everything stays home. When the view
// is cleared (an account change empties the main area, connected-workspace.js), every moved control goes back into
// the cleared tree at once, so nothing of the old view survives in the drawer.
export const PHONE_QUERY = '(max-width: 700px)';
// connected-workspace.js sends this on the document just before it empties the main area.
export const RELEASE_EVENT = 'plane-workspace-cleared';
export const MENU_TEXT = Object.freeze({menu:'Menu', close:'Close', title:'Menu', to:'To:', choose:'choose',
  claude:'Claude not linked', check:'Check'});
// The view's own controls the drawer holds, in its order: [element id, drawer section]: the tabs. The computer's
// status, its projects and the teams list are pages of their own (the tabs), so they stay in the main area.
// The chat's own filters (My messages, Filter ▾ and Team settings) stay on the chat, in a row under the bar.
const MOVES = Object.freeze([['view-nav', 'views']]);
const SECTIONS = Object.freeze(['views']);
// A press on one of these goes somewhere else in the view, so the drawer closes before it runs. More opens in place.
const LEAVES = 'button[data-view], button[data-tab]';
const FOCUSABLE = 'a[href], button, input:not([type="hidden"]), select, textarea, summary, [tabindex]:not([tabindex="-1"]), [contenteditable]';
// The bar's status word comes from the parts view's own Bots row; its mark follows the row's state, the word says it.
const TONES = Object.freeze({running:'ok', linked:'ok', planning:'active', launching:'active', failed:'bad',
  goal_unsent:'attention', unfinished:'attention', unknown:'attention'});
// The text field grows with what is written, up to about five lines, then scrolls.
export const COMPOSER_MAX_PX = 132;
const LATEST_SLACK_PX = 40; // the room's own "at the latest" distance (app.js roomAtLatest)

const inside = (node, root) => { for (let n = node; n; n = n.parentNode) if (n === root) return true; return false; };
const shown = el => { for (let n = el; n && n.tagName !== 'HTML'; n = n.parentNode) if (n.hidden) return false;
  return typeof el.getClientRects !== 'function' || el.getClientRects().length > 0; };

export function mountPhoneLayout({document, window = document.defaultView, query = PHONE_QUERY,
  MutationObserver = window?.MutationObserver, ResizeObserver = window?.ResizeObserver,
  requestFrame = window?.requestAnimationFrame?.bind(window), cancelFrame = window?.cancelAnimationFrame?.bind(window)} = {}) {
  const $ = id => document.getElementById(id);
  const html = document.documentElement, body = document.body, rail = $('rail-channel');
  if (!rail || !body) return null;
  const heading = rail.querySelector('.room-heading');
  const media = window?.matchMedia?.(query) ?? {matches:false};
  const make = (tag, className, text) => { const el = document.createElement(tag); if (className) el.className = className;
    if (text !== undefined) el.textContent = text; return el; };
  const button = (className, text, id) => { const el = make('button', className, text); el.type = 'button'; if (id) el.id = id; return el; };

  // The bar's own parts, in the room heading: the status word and Menu (phones).
  const status = make('span', 'room-status'); status.hidden = true;
  const dot = make('span', 'room-status-dot'); dot.setAttribute('aria-hidden', 'true');
  const word = make('span', 'room-status-word'); status.append(dot, word);
  const menuButton = button('pill ghost phone-menu-button', undefined, 'phone-menu-button');
  const bars = make('span', 'phone-menu-icon'); bars.setAttribute('aria-hidden', 'true');
  // While the computer asks for attention (the Hosts tab's own " · Check"), Menu says Check beside its icon, since the
  // tabs are behind it on a phone.
  const menuCheck = make('span', 'phone-menu-check', MENU_TEXT.check); menuCheck.hidden = true; menuCheck.setAttribute('aria-hidden', 'true');
  const menuLabel = make('span', 'phone-menu-label', MENU_TEXT.menu);
  menuButton.append(bars, menuCheck, menuLabel);
  menuButton.setAttribute('aria-haspopup', 'dialog'); menuButton.setAttribute('aria-expanded', 'false');
  menuButton.setAttribute('aria-controls', 'phone-menu');
  if (heading) {
    const title = heading.querySelector('.room-title-group');
    if (title?.parentNode === heading) heading.insertBefore(status, title.nextSibling ?? null); else heading.append(status);
    heading.append(menuButton);
  }
  // The pinned bar's place: above the messages, under the bar.
  const pins = make('div', 'room-pins'); pins.id = 'room-pins'; pins.hidden = true;
  rail.insertBefore(pins, $('search-results') ?? $('channel') ?? null);
  // The drawer: a scrim, then the panel with its head and one section for each group.
  const scrim = make('div', 'phone-menu-scrim'); scrim.hidden = true;
  const drawer = make('aside', 'phone-menu'); drawer.id = 'phone-menu'; drawer.hidden = true;
  drawer.setAttribute('role', 'dialog'); drawer.setAttribute('aria-modal', 'true'); drawer.setAttribute('aria-labelledby', 'phone-menu-title');
  const head = make('div', 'phone-menu-head'), title = make('h2', 'phone-menu-title', MENU_TEXT.title); title.id = 'phone-menu-title';
  const close = button('pill ghost phone-menu-close', MENU_TEXT.close);
  head.append(title, close); drawer.append(head);
  const sections = {};
  for (const name of SECTIONS) { const section = make('div', 'phone-menu-section'); section.dataset.section = name; drawer.append(section); sections[name] = section; }
  body.append(scrim, drawer);
  // The composer's recipient, as one line: To: <name> ▾ opens the choices and a choice closes them.
  let recipientToggle = null;

  let messenger = false, open = false, opener = null, disposed = false, released = false, picking = false;
  let restoreAfterLeave = false;
  const homes = new Map(); // element -> marker: where a moved control goes back to
  let pinned = null;       // {el, marker} of the request bar while it is pinned

  function moveOut(el, target) {
    if (!homes.has(el)) { const marker = document.createComment('phone-layout'); el.parentNode?.insertBefore(marker, el); homes.set(el, marker); }
    keepFocus(el, () => target.append(el));
  }
  // Back before its marker, even when the marker's tree was cleared (the control goes with it). A marker with no
  // parent left means its whole home was replaced: the control is dropped, never set down somewhere else.
  function moveHome(el) {
    const marker = homes.get(el); if (!marker) return;
    homes.delete(el);
    if (marker.parentNode) keepFocus(el, () => { marker.parentNode.insertBefore(el, marker); marker.remove(); }); else el.remove();
  }
  const setupOnly = () => rail.dataset.setupFocus === 'only' || html.dataset.workspaceView === 'setup';
  const tabbed = () => html.dataset.workspaceTab !== undefined; // mountWorkspaceTabs: Rooms is the chat alone
  const top = tag => [...body.children].find(el => el.tagName === tag) ?? null; // the page's own header and main

  function placeControls() {
    for (const [id, section] of MOVES) {
      let moved = [...homes.keys()].find(el => el.id === id);
      // Its home was cleared or drawn again: the moved one goes with the old tree, and the page's current one counts.
      if (moved && !homes.get(moved).isConnected) { moveHome(moved); moved = null; }
      const el = moved ?? $(id); if (!el) continue;
      if (messenger) { if (el.parentNode !== sections[section]) moveOut(el, sections[section]); }
      else if (homes.has(el)) moveHome(el);
    }
    // Keep each section in the table's order (a control that came later is appended after the others).
    for (const name of SECTIONS) {
      const order = MOVES.filter(([, section]) => section === name).map(([id]) => $(id)).filter(el => el?.parentNode === sections[name]);
      if (order.some((el, i) => sections[name].children[i] !== el)) for (const el of order) sections[name].append(el);
    }
  }
  // Moving a node that holds focus drops it in a browser: focus goes back to the same control, if it is still shown.
  function keepFocus(el, move) {
    const active = document.activeElement, held = active && active !== body && inside(active, el);
    move();
    if (held && document.activeElement !== active && active.isConnected !== false) active.focus?.();
  }
  // The request bar (workspace-parts.js) is pinned above the messages on a phone and wherever the workspace has its
  // tabs (Rooms is the chat alone there). A bar its parts view hides (no request, or a computer no longer shown) counts
  // as no bar.
  function placeRequests() {
    if (pinned && !pinned.marker.isConnected) { pinned.el.remove(); pinned = null; } // its parts view was replaced
    const asks = pinned?.el ?? $('setup-focus')?.querySelector('.part-requests') ?? null;
    const want = (messenger || tabbed()) && !released;
    if (want && asks && !pinned) {
      const marker = document.createComment('phone-layout');
      keepFocus(asks, () => { asks.parentNode.insertBefore(marker, asks); pins.append(asks); });
      pinned = {el:asks, marker};
    } else if (!want && pinned) {
      const {el, marker} = pinned; pinned = null;
      keepFocus(el, () => { marker.parentNode.insertBefore(el, marker); marker.remove(); });
    }
    const empty = !pinned || pinned.el.hidden || !!pinned.marker.parentNode?.hidden; // the parts view hid itself
    if (pins.hidden !== empty) pins.hidden = empty;
  }
  function paintCheck() {
    const raised = [...($('view-nav')?.querySelectorAll('.tab-attention') ?? [])].some(mark => !mark.hidden);
    if (menuCheck.hidden !== !raised) menuCheck.hidden = !raised;
    const label = raised ? `${MENU_TEXT.menu} · ${MENU_TEXT.check}` : MENU_TEXT.menu;
    if (menuLabel.textContent !== label) menuLabel.textContent = label;
  }
  function paintStatus() {
    const parts = $('setup-focus')?.querySelector('.workspace-parts') ?? null;
    const live = parts && !parts.hidden;
    const provider = live ? parts.querySelector('.part[data-part="provider"]') : null, bots = live ? parts.querySelector('.part[data-part="bots"]') : null;
    let text = '', tone = 'idle';
    if (provider && !provider.hidden && provider.dataset.state && provider.dataset.state !== 'linked') { text = MENU_TEXT.claude; tone = 'attention'; }
    else if (bots) { text = bots.querySelector('.part-status')?.textContent?.trim() ?? ''; tone = TONES[bots.dataset.state] ?? 'idle'; }
    if (word.textContent !== text) word.textContent = text;
    if (status.dataset.tone !== tone) status.dataset.tone = tone;
    if (status.hidden !== !text) status.hidden = !text;
  }
  function paintRecipient() {
    const picker = $('work-recipient'), choices = $('work-recipient-choices');
    if (!picker || !choices) return;
    if (!recipientToggle) {
      recipientToggle = button('phone-recipient', undefined, 'work-recipient-toggle');
      recipientToggle.setAttribute('aria-controls', 'work-recipient-choices'); recipientToggle.setAttribute('aria-expanded', 'false');
      const arrow = make('span', 'phone-recipient-arrow', '▾'); arrow.setAttribute('aria-hidden', 'true');
      recipientToggle.append(make('span', 'phone-recipient-name'), arrow);
      recipientToggle.addEventListener('click', () => { if (!recipientToggle.disabled) setPicking(!picking); });
      choices.addEventListener('click', event => { if (picking && event.detail > 0) setPicking(false, true); }); // a tap chooses; arrow keys move
      choices.addEventListener('change', () => paintRecipient());
      picker.addEventListener('focusout', event => { if (picking && !inside(event.relatedTarget, picker)) setPicking(false); });
      picker.insertBefore(recipientToggle, choices);
    }
    const checked = choices.querySelector('input:checked');
    const name = checked ? (checked.parentNode?.querySelector('span')?.textContent ?? checked.value) : MENU_TEXT.choose;
    const text = `${MENU_TEXT.to} ${name}`, label = recipientToggle.children[0];
    if (label.textContent !== text) label.textContent = text;
    const disabled = !!picker.disabled;
    if (recipientToggle.disabled !== disabled) recipientToggle.disabled = disabled;
    if (disabled && picking) setPicking(false);
  }
  function setPicking(next, returnFocus = false) {
    const picker = $('work-recipient'), choices = $('work-recipient-choices');
    picking = next && (messenger || tabbed()); // the one-line recipient: on a phone, and in Rooms wherever there are tabs
    picker?.classList?.toggle('phone-picking', picking);
    recipientToggle?.setAttribute('aria-expanded', String(picking));
    if (picking) (choices?.querySelector('input:checked') ?? choices?.querySelector('input'))?.focus?.();
    else if (returnFocus) recipientToggle?.focus?.();
  }
  function growComposer() {
    const field = $('work-body'); if (!field?.style) return;
    if (!messenger) { if (field.style.height) field.style.height = ''; return; }
    field.style.height = 'auto';
    const height = field.scrollHeight || 0;
    field.style.height = height ? `${Math.min(height, COMPOSER_MAX_PX)}px` : '';
  }
  function paintLatest() {
    const channel = $('channel'); if (!channel) return;
    const at = String(channel.scrollHeight - channel.clientHeight - channel.scrollTop <= LATEST_SLACK_PX);
    if (rail.dataset.atLatest !== at) rail.dataset.atLatest = at;
  }
  // While the drawer is open, the rest of the page is inert.
  function setInert() { for (const el of [top('HEADER'), top('MAIN')]) if (el && 'inert' in el) el.inert = open; }

  // The view was cleared: every moved control goes home into the cleared tree, and the layout stops.
  function release() {
    if (released) return;
    released = true; messenger = false;
    setOpen(false, false); setPicking(false);
    restoreAfterLeave = false; opener = null;
    placeControls(); placeRequests();
    delete html.dataset.phoneLayout;
  }
  function sync() {
    if (disposed || released) return;
    if (!rail.isConnected) { release(); return; }
    const next = !!media.matches && !setupOnly();
    if (next !== messenger) {
      messenger = next;
      if (!messenger && open) setOpen(false, false);
      if (!messenger && !tabbed() && picking) setPicking(false);
      if (messenger) html.dataset.phoneLayout = 'messenger'; else delete html.dataset.phoneLayout;
    }
    placeControls(); placeRequests(); paintStatus(); paintCheck(); paintRecipient(); paintLatest();
  }
  // Changes in the page are many and come in bursts: one sync per frame.
  let frame = null;
  function schedule() {
    if (frame !== null || disposed) return;
    const run = () => { frame = null; sync(); };
    frame = requestFrame ? requestFrame(run) : setTimeout(run, 16);
  }

  function setOpen(next, restore = true) {
    if (next && (!messenger || open)) return;
    if (!next && !open) return;
    open = next;
    drawer.hidden = scrim.hidden = !open;
    menuButton.setAttribute('aria-expanded', String(open));
    setInert();
    if (open) { opener = document.activeElement; close.focus(); return; }
    if (restore) restoreFocus();
    else restoreAfterLeave = true;
  }
  // Focus goes back to what opened the drawer, unless a press inside it already took focus somewhere else (a dialog).
  function restoreFocus() {
    restoreAfterLeave = false;
    const active = document.activeElement;
    if (!active || active === body || inside(active, drawer)) {
      const back = opener && opener.isConnected !== false && shown(opener) ? opener : menuButton;
      back.focus?.();
    }
    opener = null;
  }
  // Tab and Shift+Tab stay inside the open drawer.
  function trap(event) {
    const items = [...drawer.querySelectorAll(FOCUSABLE)].filter(el => !el.disabled && shown(el));
    if (!items.length) return;
    const first = items[0], last = items[items.length - 1], active = document.activeElement;
    if (event.shiftKey && (active === first || !inside(active, drawer))) { event.preventDefault(); last.focus(); }
    else if (!event.shiftKey && (active === last || !inside(active, drawer))) { event.preventDefault(); first.focus(); }
  }
  // The topmost layer answers Escape: the recipient choices, then the drawer. An open dialog (a task, a message's
  // details, team settings) answers its own.
  function keydown(event) {
    if (disposed || released) return;
    if (event.key === 'Tab' && open && !document.querySelector('dialog[open]')) { trap(event); return; }
    if (event.key !== 'Escape' || event.defaultPrevented || event.isComposing) return;
    if (document.querySelector('dialog[open]')) return;
    if (picking) { event.preventDefault(); setPicking(false, true); }
    else if (open) { event.preventDefault(); setOpen(false); }
  }
  // A press that goes elsewhere closes the drawer before its own handler runs; once it has run, focus returns to Menu
  // unless the press moved it (a dialog it opened keeps it).
  function leavingPress(event) { if (open && event.target?.closest?.(LEAVES) && inside(event.target, drawer)) setOpen(false, false); }
  function afterPress(event) {
    if (event.target === close || inside(event.target, close)) { setOpen(false); return; }
    if (restoreAfterLeave) restoreFocus();
  }
  function outsidePress(event) {
    if (picking && !inside(event.target, $('work-recipient'))) setPicking(false);
  }

  menuButton.addEventListener('click', () => setOpen(!open));
  scrim.addEventListener('click', () => setOpen(false));
  drawer.addEventListener('click', leavingPress, true);
  drawer.addEventListener('click', afterPress);
  document.addEventListener('keydown', keydown, true);
  document.addEventListener('pointerdown', outsidePress, true);
  document.addEventListener(RELEASE_EVENT, release);
  const field = $('work-body');
  field?.addEventListener('input', growComposer);
  field?.addEventListener('focus', growComposer);
  $('work-form')?.addEventListener('submit', () => setTimeout(growComposer, 0));
  const channel = $('channel');
  channel?.addEventListener('scroll', paintLatest, {passive:true});
  const mediaChange = () => sync();
  if (media.addEventListener) media.addEventListener('change', mediaChange); else media.addListener?.(mediaChange);
  // The phone's visible area: the on-screen keyboard shrinks it, and a phone may scroll the page under it to show the
  // field. The page takes exactly that height and follows that offset, so the bar stays on screen.
  const viewport = window?.visualViewport;
  const fit = () => {
    if (disposed || !viewport) return;
    html.style?.setProperty?.('--phone-viewport-height', `${Math.round(viewport.height)}px`);
    html.style?.setProperty?.('--phone-viewport-top', `${Math.max(0, Math.round(viewport.offsetTop || 0))}px`);
  };
  viewport?.addEventListener?.('resize', fit); viewport?.addEventListener?.('scroll', fit); fit();
  const observer = MutationObserver ? new MutationObserver(schedule) : null;
  observer?.observe(body, {subtree:true, childList:true, attributes:true,
    attributeFilter:['class', 'hidden', 'disabled', 'data-setup-focus', 'data-state']});
  const htmlObserver = MutationObserver ? new MutationObserver(schedule) : null;
  htmlObserver?.observe(html, {attributes:true, attributeFilter:['data-workspace-view', 'data-workspace-tab']});
  // The floating Jump to latest sits just above the composer, whatever its height.
  const composer = $('work-loop');
  const sizes = ResizeObserver && composer ? new ResizeObserver(() => {
    rail.style?.setProperty?.('--phone-composer-height', `${Math.round(composer.offsetHeight || 0)}px`); paintLatest(); }) : null;
  sizes?.observe(composer);
  sync();

  function dispose() {
    if (disposed) return;
    release(); disposed = true;
    if (frame !== null) { (requestFrame && cancelFrame ? cancelFrame : clearTimeout)(frame); frame = null; }
    observer?.disconnect(); htmlObserver?.disconnect(); sizes?.disconnect();
    if (media.removeEventListener) media.removeEventListener('change', mediaChange); else media.removeListener?.(mediaChange);
    viewport?.removeEventListener?.('resize', fit); viewport?.removeEventListener?.('scroll', fit);
    for (const name of ['--phone-viewport-height', '--phone-viewport-top']) html.style?.removeProperty?.(name);
    document.removeEventListener('keydown', keydown, true);
    document.removeEventListener('pointerdown', outsidePress, true);
    document.removeEventListener(RELEASE_EVENT, release);
    channel?.removeEventListener?.('scroll', paintLatest);
    for (const el of [status, menuButton, pins, scrim, drawer, recipientToggle]) el?.remove();
  }
  return Object.freeze({sync, dispose, release, open:() => setOpen(true), close:() => setOpen(false),
    get messenger() { return messenger; }, get isOpen() { return open; },
    get picking() { return picking; }, get released() { return released; }, drawer, menuButton, pins, scrim});
}

// The workspace's tabs: Rooms and Tasks (the views app.js draws), and a page each for the rest of the workspace. Fleets
// is the teams list (the team chosen there is the one Rooms, Tasks, Projects and Bots show), Hosts the computer and its
// status, Projects the team's projects, Bots the bots in the team, and Connectors the sign-ins the computer holds
// (Claude's today, so GitHub's and others' can join it). A page shows the view's own controls where they already are,
// never a copy: workspace.css shows each page's part of the view under <html data-workspace-tab>, and Rooms is the chat
// alone at every width. The choice is kept for this visit, in this browser tab (sessionStorage); the view's address
// stays the one the website gave it. The setup form, and a computer whose first-team setup takes the view, have no
// tabs (no data-workspace-tab), so they look as they did before. A started computer with no team yet
// (data-setup-focus="start", connected-workspace.js) has them: see START_TEXT.
export const TABS = Object.freeze(['rooms', 'tasks', 'fleets', 'hosts', 'projects', 'bots', 'connectors']);
export const TAB_KEY = 'claudlobby:workspace-tab';
// Each page's heading, its one line, and the line it shows while it has nothing to show.
export const PAGE_TEXT = Object.freeze({
  fleets:Object.freeze({title:'Fleets', lede:'Your teams. The one you choose is the team in Rooms, Tasks, Projects and Bots.',
    empty:'No teams to show yet.'}),
  hosts:Object.freeze({title:'Hosts', lede:'The computers your teams run on, and how each one is doing.',
    empty:'No computer to show yet.'}),
  projects:Object.freeze({title:'Projects', lede:'What the team named above works on, kept on its computer.',
    empty:'Projects show here once your computer is connected and runs one team.'}),
  bots:Object.freeze({title:'Bots', lede:'The bots in this team. Choose one to see how it is doing in Rooms.',
    empty:'No bots to show yet.'}),
  connectors:Object.freeze({title:'Connectors',
    lede:'The sign-ins your computer uses for your teams. Claude is here today; GitHub and others come later.',
    empty:'Sign-ins show here once your computer is connected.'})});
export const SWITCH_TEXT = 'Switch team';
// Before a team, Rooms and Tasks are pages too, each with one plain line, and Rooms has one button to the tab that holds
// the next step: Connectors (Claude's row, with its Link Claude) until Claude is linked, then Bots (the team's start).
// Bots shows the starter team (the parts' Bots row) under its title, with no second line of its own. The tabs open on Connectors while Claude is not
// linked. Once Start team is approved the view comes to Rooms, which says the team is starting, with no button, until
// its chat opens there and the lead asks what to work on.
export const START_TEXT = Object.freeze({
  rooms:'Your team’s chat starts here once Claude is linked.', toConnectors:'Go to Connectors',
  roomsLinked:'Your team’s chat starts here once your team starts.', toBots:'Go to Bots',
  roomsStarting:'Starting your team… This can take a few minutes. Your lead will say hello here and ask what to work on.',
  tasks:'Your team’s tasks show here once it starts.'});
// The Bots row's states (workspace-parts.js, from team.start) in which Rooms says the team is starting.
const STARTING = Object.freeze(['planning', 'launching']);
// The pages' words before a team, where they differ from PAGE_TEXT's.
const START_PAGES = Object.freeze({
  rooms:Object.freeze({title:'Rooms', lede:'', empty:START_TEXT.rooms}),
  roomsLinked:Object.freeze({title:'Rooms', lede:'', empty:START_TEXT.roomsLinked}),
  roomsStarting:Object.freeze({title:'Rooms', lede:'', empty:START_TEXT.roomsStarting}),
  tasks:Object.freeze({title:'Tasks', lede:'', empty:START_TEXT.tasks}),
  bots:Object.freeze({...PAGE_TEXT.bots, lede:''})});

// index.html keeps to the attributes the website admits, so the marks the view reads beyond them are added on load:
// each tab button's name (data-tab) from its id (tab-rooms, tab-tasks, …; #tab-page is a page's heading, not a tab),
// and Filter's ▾ hidden from screen readers.
// app.js calls this before anything reads the tabs; mountWorkspaceTabs calls it again, which changes nothing.
export function markViewControls(document) {
  for (const name of TABS) {
    const button = document.getElementById(`tab-${name}`);
    if (button && button.dataset.tab !== name) button.dataset.tab = name;
  }
  document.getElementById('room-options')?.querySelector('.room-options-arrow')?.setAttribute('aria-hidden', 'true');
}

// onTab(tab): told each time the tab shown changes (null: no tab), so a page can read what it shows as it opens.
export function mountWorkspaceTabs({document, window = document.defaultView, storage, onTab = () => {},
  MutationObserver = window?.MutationObserver, requestFrame = window?.requestAnimationFrame?.bind(window),
  cancelFrame = window?.cancelAnimationFrame?.bind(window)} = {}) {
  const $ = id => document.getElementById(id);
  const html = document.documentElement, body = document.body, nav = $('view-nav'), rail = $('rail-channel');
  if (!nav || !rail || !body) return null;
  markViewControls(document);
  if (storage === undefined) { try { storage = window?.sessionStorage ?? null; } catch { storage = null; } }
  const page = $('tab-page'), title = $('tab-page-title'), lede = $('tab-page-lede'), empty = $('tab-page-empty');
  const setupOnly = () => rail.dataset.setupFocus === 'only' || html.dataset.workspaceView === 'setup';
  const beforeTeam = () => rail.dataset.setupFocus === 'start';
  // app.js's view: Rooms (body.rooms-view), Tasks (its lists shown) or one of More's.
  const appView = () => body.classList.contains('rooms-view') ? 'rooms' : $('rail-right')?.hidden === false ? 'tasks' : 'more';
  const shownTo = el => { if (!el) return false; for (let n = el; n && n !== body; n = n.parentNode) if (n.hidden) return false; return true; };
  const setHidden = (el, value) => { if (el && el.hidden !== value) el.hidden = value; };
  const setText = (el, text) => { if (el && el.textContent !== text) el.textContent = text; };
  const parts = () => $('setup-focus')?.querySelector('.workspace-parts') ?? null;
  const linked = () => parts()?.querySelector('.part[data-part="provider"]')?.dataset.state === 'linked';
  const starting = () => STARTING.includes(parts()?.querySelector('.part[data-part="bots"]')?.dataset.state);
  // What each page shows, by the hidden flags the view itself sets: none of it shown, and the page says so in a line.
  // Before a team, Rooms and Tasks have nothing to show, and Bots shows the starter team in the parts' Bots row.
  const filled = {
    rooms:() => false, tasks:() => false,
    fleets:() => !!$('fleet-tabs')?.querySelector('[data-fleet]'),
    hosts:() => shownTo(parts()) || shownTo($('owner-session')),
    projects:() => shownTo(parts()?.querySelector('.part-projects')),
    bots:() => !!$('fleet')?.children.length || beforeTeam() && shownTo(parts()?.querySelector('.part[data-part="bots"]')),
    connectors:() => shownTo(parts()?.querySelector('.part[data-part="provider"]'))};
  // Each tab's page words: PAGE_TEXT, and before a team START_PAGES' (linked: Claude is linked; going: a start is under way).
  const pageText = (name, start, linked, going) => !start ? PAGE_TEXT[name] ?? null
    : START_PAGES[name !== 'rooms' ? name : going ? 'roomsStarting' : linked ? 'roomsLinked' : name] ?? PAGE_TEXT[name] ?? null;
  // Rooms' one button before a team: to the tab with the next step (paint names it in data-target).
  const go = document.createElement('button');
  go.type = 'button'; go.id = 'tab-page-go'; go.className = 'pill setup-primary tab-page-go'; go.hidden = true;
  page?.append(go);
  // The button hides once its page goes, so focus moves to the page it opened, never to the document.
  if (title) title.tabIndex = -1;
  go.addEventListener('click', () => { chosen = true; select(go.dataset.target); title?.focus?.(); });

  let tab = 'rooms', back = 'rooms', lastView = appView(), released = false, disposed = false, heard;
  let startSeen = false; // the tabs opened on Connectors once for a computer with no team yet and Claude not linked
  let chosen = false;    // the person pressed a tab in this visit (the restored tab is not their press)
  const read = () => { try { const value = storage?.getItem(TAB_KEY); return TABS.includes(value) ? value : null; } catch { return null; } };
  const save = () => { try { storage?.setItem(TAB_KEY, tab); } catch { /* kept for this page only */ } };

  // The room's bar names its team; beside the name, ▾ opens a small menu of the teams in place. A team chosen there is
  // the teams list's own press (app.js picks it), and the view stays where it is.
  const switcher = document.createElement('button');
  switcher.type = 'button'; switcher.id = 'room-team-switch'; switcher.className = 'pill ghost room-team-switch';
  switcher.textContent = '▾'; switcher.title = SWITCH_TEXT; switcher.setAttribute('aria-label', SWITCH_TEXT); switcher.hidden = true;
  switcher.setAttribute('aria-haspopup', 'menu'); switcher.setAttribute('aria-expanded', 'false');
  switcher.setAttribute('aria-controls', 'room-team-menu');
  const menu = document.createElement('div');
  menu.id = 'room-team-menu'; menu.className = 'room-team-menu'; menu.hidden = true;
  menu.setAttribute('role', 'menu'); menu.setAttribute('aria-label', SWITCH_TEXT);
  rail.querySelector('.room-title-group')?.append(switcher, menu);
  const teams = () => [...($('fleet-tabs')?.querySelectorAll('[data-fleet]') ?? [])].filter(b => b.dataset.fleet !== 'all' && b.dataset.teamHidden !== 'true');
  let menuOpen = false;
  const tabButtons = [...nav.querySelectorAll('button[data-tab]')];

  // <html data-workspace-tab> names the tab shown, and data-workspace-page marks the five pages; More's views have
  // neither, so they keep their own layout.
  const mark = (name, value) => { if (value === null) { if (html.dataset[name] !== undefined) delete html.dataset[name]; }
    else if (html.dataset[name] !== value) html.dataset[name] = value; };
  function paint() {
    const shown = released || setupOnly() || !TABS.includes(tab) ? null : tab;
    const start = beforeTeam(), linkedNow = start && linked(), startingNow = start && starting();
    const text = shown ? pageText(shown, start, linkedNow, startingNow) : null;
    mark('workspaceTab', shown); mark('workspacePage', text ? '' : null);
    if (shown !== heard) { heard = shown; try { onTab(shown); } catch (error) { console.error('workspace tab listener', error); } }
    for (const button of tabButtons) {
      const current = button.dataset.tab === tab;
      button.classList.toggle('on', current);
      if (current && button.getAttribute('aria-current') !== 'page') button.setAttribute('aria-current', 'page');
      else if (!current && button.getAttribute('aria-current') !== null) button.removeAttribute('aria-current');
    }
    setHidden(page, !text);
    if (text) {
      const none = !filled[shown]();
      setText(title, text.title); setText(lede, text.lede); setHidden(lede, !text.lede);
      setText(empty, none ? text.empty : ''); setHidden(empty, !none);
    }
    const going = shown === 'rooms' && start && !startingNow;
    setHidden(go, !going);
    if (going) { go.dataset.target = linkedNow ? 'bots' : 'connectors'; setText(go, linkedNow ? START_TEXT.toBots : START_TEXT.toConnectors); }
    // Fleets lists the teams itself, so ▾ stands down there.
    setHidden(switcher, released || tab === 'fleets' || !$('fleet-tabs')?.querySelector('[data-fleet]:not([data-fleet="all"])'));
    if (menuOpen && switcher.hidden) setMenu(false);
  }
  // A page whose content sits in a disclosure opens it: Bots is its drawer's list, and Hosts opens Computers & status.
  const unfold = el => { if (el && el.tagName === 'DETAILS' && !el.open) el.open = true; };
  // persist: kept for the visit; an automatic choice (opening, below) is not, so a reload keeps the person's own.
  function select(next, persist = true) {
    if (released || disposed || !TABS.includes(next)) return;
    if (next === 'fleets' && tab !== 'fleets') back = tab;
    tab = next; if (persist) save();
    if (next === 'hosts') unfold($('computers-details'));
    if (next === 'bots') unfold(document.querySelector('.sidebar-bots'));
    paint();
  }
  // A tab press. Rooms and Tasks also carry app.js's own view press, which runs first.
  function navPress(event) {
    const button = event.target?.closest?.('button[data-tab]');
    if (button && !button.disabled) { chosen = true; select(button.dataset.tab); }
  }
  // Presses on a page that lead elsewhere, seen before app.js handles them (it may draw the pressed control again), so
  // this stays a capture listener that only reads the press and changes the tab, never the page's DOM:
  // a team chosen on Fleets goes back to the tab shown before it, and a bot chosen or messaged in Bots opens Rooms,
  // where its details, its conversation and the message box are.
  function pagePress(event) {
    const target = event.target;
    const within = (selector, home) => target?.closest?.(selector)?.closest?.(home);
    if (tab === 'fleets' && within('button[data-fleet]', '#fleet-tabs')) select(back);
    else if (tab === 'bots' && within('[data-bot-inspect], [data-bot-message]', '#fleet')) select('rooms');
  }
  // The menu is drawn from the teams list each time it opens; it lists only, and a choice presses the list's own team.
  const choices = () => [...menu.children];
  function setMenu(next, returnFocus = false) {
    if (next && (switcher.hidden || released || disposed)) return;
    if (next === menuOpen) return;
    menuOpen = next;
    menu.replaceChildren(...(next ? teams().map(team => {
      const item = document.createElement('button');
      item.type = 'button'; item.className = 'room-team-choice'; item.textContent = team.dataset.label || team.dataset.fleet;
      item.setAttribute('role', 'menuitemradio'); item.setAttribute('aria-checked', String(team.classList.contains('on')));
      item.addEventListener('click', () => { setMenu(false, true); if (team.isConnected && !team.disabled) team.click(); });
      return item;
    }) : []));
    setHidden(menu, !next);
    switcher.setAttribute('aria-expanded', String(next));
    if (next) (choices().find(item => item.getAttribute('aria-checked') === 'true') ?? choices()[0])?.focus?.();
    else if (returnFocus) switcher.focus?.();
  }
  // Arrows, Home and End move along the teams; Escape closes and returns to ▾; Tab closes and moves on.
  function menuKey(event) {
    const items = choices(), at = items.indexOf(document.activeElement);
    const to = {ArrowDown:at + 1, ArrowUp:at - 1, Home:0, End:items.length - 1}[event.key];
    if (to !== undefined && items.length) { event.preventDefault(); items[(to + items.length) % items.length].focus?.(); }
    else if (event.key === 'Escape') { event.preventDefault(); setMenu(false, true); }
    else if (event.key === 'Tab') setMenu(false);
  }
  // A press anywhere else closes it.
  function outsidePress(event) {
    if (menuOpen && !inside(event.target, menu) && !inside(event.target, switcher)) setMenu(false);
  }

  function release() {
    if (released) return;
    released = true; setMenu(false); paint();
  }
  // A computer with no team yet opens on Connectors, once, while Claude is not linked and the person has not chosen a
  // tab: the next step is there. True when it did, so the caller leaves the tab alone. The first sight of the state is
  // marked either way.
  function opening() {
    if (startSeen || setupOnly() || !beforeTeam()) return false;
    startSeen = true;
    if (chosen || linked()) return false;
    select('connectors', false); return true;
  }
  function sync() {
    if (disposed || released) return;
    if (!rail.isConnected) { release(); return; }
    if (opening()) return;
    // The view moved by itself (Open team in All agents, or a view of More's): its tab follows.
    const view = appView();
    if (view !== lastView) { lastView = view; if (tab !== view) { tab = view; if (TABS.includes(view)) save(); } }
    paint();
  }
  let frame = null;
  function schedule() {
    if (frame !== null || disposed) return;
    const run = () => { frame = null; sync(); };
    frame = requestFrame ? requestFrame(run) : setTimeout(run, 16);
  }

  nav.addEventListener('click', navPress);
  document.addEventListener('click', pagePress, true);
  switcher.addEventListener('click', () => setMenu(!menuOpen, true));
  menu.addEventListener('keydown', menuKey);
  document.addEventListener('pointerdown', outsidePress, true);
  document.addEventListener(RELEASE_EVENT, release);
  // Attributes anywhere (the view's own hidden flags and classes), and children only where a page's content is drawn,
  // so streamed messages never wake it.
  const observer = MutationObserver ? new MutationObserver(schedule) : null;
  observer?.observe(body, {subtree:true, attributes:true, attributeFilter:['class', 'hidden', 'data-setup-focus']});
  observer?.observe(html, {attributes:true, attributeFilter:['data-workspace-view']});
  for (const id of ['fleet-tabs', 'fleet', 'setup-focus']) { const el = $(id); if (el) observer?.observe(el, {childList:true}); }
  // Back where this visit left off, by the tab's own press (Rooms and Tasks are app.js's views, drawn by theirs).
  const saved = read();
  const restore = tabButtons.find(button => button.dataset.tab === saved);
  if (!opening() && restore && !restore.hidden && !restore.disabled) restore.click();
  chosen = false;
  paint();

  function dispose() {
    if (disposed) return;
    disposed = true;
    if (frame !== null) { (requestFrame && cancelFrame ? cancelFrame : clearTimeout)(frame); frame = null; }
    observer?.disconnect();
    nav.removeEventListener('click', navPress);
    document.removeEventListener('click', pagePress, true);
    document.removeEventListener('pointerdown', outsidePress, true);
    document.removeEventListener(RELEASE_EVENT, release);
    switcher.remove(); menu.remove(); go.remove();
    mark('workspaceTab', null); mark('workspacePage', null);
    setHidden(page, true);
  }
  return Object.freeze({select, sync, dispose, release, get tab() { return tab; }, get released() { return released; },
    get menuOpen() { return menuOpen; }, switcher, menu});
}
