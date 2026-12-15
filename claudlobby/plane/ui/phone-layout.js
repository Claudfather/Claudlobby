// The workspace on a phone, and its chat floated over a wide page. Presentation only: nothing here reads, sends, answers
// or decides anything. It moves the view's own controls (never copies them, so every handler and safety check stays
// theirs) and puts each one back exactly where it was.
// Below PHONE_QUERY the chat is the view, as in a messenger: a slim bar (the team's name, one status word and Menu),
// the messages filling the height, and the composer at the bottom. Menu opens a drawer on the right that holds the
// computer's status rows and Projects, the views (Rooms, Tasks, More), My messages, and Filters & teams with what it
// opens. A request waiting for the person is one bar pinned above the messages; its own list and buttons answer it.
// Wider, Expand chat floats the chat over most of the page and Put away (or Escape) returns it.
// The setup form is never rearranged: while the computer's setup takes the view, everything stays home. When the view
// is cleared (an account change empties the main area, connected-workspace.js), every moved control goes back into
// the cleared tree at once, so nothing of the old view survives in the drawer.
export const PHONE_QUERY = '(max-width: 700px)';
// connected-workspace.js sends this on the document just before it empties the main area.
export const RELEASE_EVENT = 'plane-workspace-cleared';
export const MENU_TEXT = Object.freeze({menu:'Menu', close:'Close', title:'Menu', expand:'Expand chat', putAway:'Put away',
  to:'To:', choose:'choose', claude:'Claude not linked', chat:'Team chat'});
// The view's own controls the drawer holds, in its order: [element id, drawer section, when it moves].
// Filters & teams opens its search, filters and teams list in place, under it, inside the drawer.
const MOVES = Object.freeze([
  ['setup-focus', 'status', s => s.shared],
  ['view-nav', 'views'],
  ['room-history-view', 'room'], ['room-options', 'room'], ['team-settings', 'room'],
  ['search', 'options'], ['room-focus', 'options'],
  // While the connection asks to be reconnected, its card stays above the chat where the person sees it.
  ['rail-fleet', 'options', s => !s.reconnect]]);
const SECTIONS = Object.freeze(['status', 'views', 'room', 'options']);
// A press on one of these goes somewhere else in the view, so the drawer closes before it runs (a dialog it opens keeps
// focus). Every other control in the drawer (Filters & teams, the disclosures, Projects, the computer's own buttons)
// works in place.
const LEAVES = 'button[data-view], #room-history-view, #team-settings, button[data-fleet], [data-bot-inspect]';
const FOCUSABLE = 'a[href], button, input:not([type="hidden"]), select, textarea, summary, [tabindex]:not([tabindex="-1"]), [contenteditable]';
// The bar's status word comes from the parts view's own Bots row; its mark follows the row's state, the word says it.
const TONES = Object.freeze({running:'ok', linked:'ok', planning:'active', launching:'active', failed:'bad',
  goal_unsent:'attention', unknown:'attention'});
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

  // The bar's own parts, in the room heading: the status word, Expand chat (wide screens) and Menu (phones).
  const status = make('span', 'room-status'); status.hidden = true;
  const dot = make('span', 'room-status-dot'); dot.setAttribute('aria-hidden', 'true');
  const word = make('span', 'room-status-word'); status.append(dot, word);
  const expand = button('pill ghost chat-expand', MENU_TEXT.expand, 'chat-expand'); expand.setAttribute('aria-expanded', 'false');
  const menuButton = button('pill ghost phone-menu-button', undefined, 'phone-menu-button');
  const bars = make('span', 'phone-menu-icon'); bars.setAttribute('aria-hidden', 'true');
  menuButton.append(bars, make('span', 'phone-menu-label', MENU_TEXT.menu));
  menuButton.setAttribute('aria-haspopup', 'dialog'); menuButton.setAttribute('aria-expanded', 'false');
  menuButton.setAttribute('aria-controls', 'phone-menu');
  if (heading) {
    const title = heading.querySelector('.room-title-group');
    if (title?.parentNode === heading) heading.insertBefore(status, title.nextSibling ?? null); else heading.append(status);
    heading.append(expand, menuButton);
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
  const floatScrim = make('div', 'chat-expand-scrim'); floatScrim.hidden = true;
  body.append(scrim, drawer, floatScrim);
  // The composer's recipient, as one line: To: <name> ▾ opens the choices and a choice closes them.
  let recipientToggle = null;

  let messenger = false, open = false, expanded = false, opener = null, disposed = false, released = false, picking = false;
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
  const state = () => ({shared:rail.dataset.setupFocus === 'shared',
    reconnect:$('owner-session')?.dataset?.reconnectRequired !== undefined});
  const setupOnly = () => rail.dataset.setupFocus === 'only' || html.dataset.workspaceView === 'setup';
  const roomsView = () => body.classList.contains('rooms-view');
  const top = tag => [...body.children].find(el => el.tagName === tag) ?? null; // the page's own header and main

  function placeControls() {
    const s = state();
    for (const [id, section, when] of MOVES) {
      let moved = [...homes.keys()].find(el => el.id === id);
      // Its home was cleared or drawn again: the moved one goes with the old tree, and the page's current one counts.
      if (moved && !homes.get(moved).isConnected) { moveHome(moved); moved = null; }
      const el = moved ?? $(id); if (!el) continue;
      const want = messenger && (!when || when(s));
      if (want) { if (el.parentNode !== sections[section]) moveOut(el, sections[section]); }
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
  // The request bar (workspace-parts.js) is pinned above the messages on a phone and in the floated chat. A bar its
  // parts view hides (no request, or a computer no longer shown) counts as no bar.
  function placeRequests() {
    if (pinned && !pinned.marker.isConnected) { pinned.el.remove(); pinned = null; } // its parts view was replaced
    const asks = pinned?.el ?? $('setup-focus')?.querySelector('.part-requests') ?? null;
    const want = (messenger || expanded) && !released;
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
    picking = next && messenger;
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
  // While the drawer or the floated chat is open, the rest of the page is inert.
  const inertFor = () => open ? [top('HEADER'), top('MAIN')]
    : expanded ? [top('HEADER'), ...[...(top('MAIN')?.children ?? [])].filter(el => el !== rail)] : [];
  let inerted = [];
  function setInert() {
    const next = inertFor();
    for (const el of inerted) if (!next.includes(el) && 'inert' in el) el.inert = false;
    for (const el of next) if (el && 'inert' in el) el.inert = true;
    inerted = next.filter(Boolean);
  }

  // The view was cleared: every moved control goes home into the cleared tree, and the layout stops.
  function release() {
    if (released) return;
    released = true; messenger = false;
    setOpen(false, false); setExpanded(false); setPicking(false);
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
      if (messenger && expanded) setExpanded(false);
      if (!messenger && picking) setPicking(false);
      if (messenger) html.dataset.phoneLayout = 'messenger'; else delete html.dataset.phoneLayout;
    }
    if (expanded && (!roomsView() || setupOnly())) setExpanded(false);
    placeControls(); placeRequests(); paintStatus(); paintRecipient(); paintLatest();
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
  function setExpanded(next) {
    if (next && (messenger || released || !roomsView() || setupOnly())) return;
    if (expanded === next) return;
    expanded = next;
    body.classList.toggle('chat-expanded', expanded);
    floatScrim.hidden = !expanded;
    expand.textContent = expanded ? MENU_TEXT.putAway : MENU_TEXT.expand;
    expand.setAttribute('aria-expanded', String(expanded));
    // The floated chat is a dialog over the page.
    if (expanded) { rail.setAttribute('role', 'dialog'); rail.setAttribute('aria-modal', 'true'); rail.setAttribute('aria-label', MENU_TEXT.chat); }
    else for (const name of ['role', 'aria-modal', 'aria-label']) rail.removeAttribute?.(name);
    setInert();
    placeRequests();
  }
  // Tab and Shift+Tab stay inside the open drawer or the floated chat.
  function trap(event, box) {
    const items = [...box.querySelectorAll(FOCUSABLE)].filter(el => !el.disabled && shown(el));
    if (!items.length) return;
    const first = items[0], last = items[items.length - 1], active = document.activeElement;
    if (event.shiftKey && (active === first || !inside(active, box))) { event.preventDefault(); last.focus(); }
    else if (!event.shiftKey && (active === last || !inside(active, box))) { event.preventDefault(); first.focus(); }
  }
  // The topmost layer answers Escape: the recipient choices, then the drawer, then the floated chat. An open dialog
  // (a task, a message's details, team settings) answers its own.
  function keydown(event) {
    if (disposed || released) return;
    if (event.key === 'Tab' && (open || expanded) && !document.querySelector('dialog[open]')) { trap(event, open ? drawer : rail); return; }
    if (event.key !== 'Escape' || event.defaultPrevented || event.isComposing) return;
    if (document.querySelector('dialog[open]')) return;
    if (picking) { event.preventDefault(); setPicking(false, true); }
    else if (open) { event.preventDefault(); setOpen(false); }
    else if (expanded) { event.preventDefault(); setExpanded(false); expand.focus(); }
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
  expand.addEventListener('click', () => { setExpanded(!expanded); expand.focus?.(); });
  floatScrim.addEventListener('click', () => setExpanded(false));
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
    attributeFilter:['class', 'hidden', 'disabled', 'data-setup-focus', 'data-reconnect-required', 'data-state']});
  const htmlObserver = MutationObserver ? new MutationObserver(schedule) : null;
  htmlObserver?.observe(html, {attributes:true, attributeFilter:['data-workspace-view']});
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
    for (const el of [status, expand, menuButton, pins, scrim, drawer, floatScrim, recipientToggle]) el?.remove();
  }
  return Object.freeze({sync, dispose, release, open:() => setOpen(true), close:() => setOpen(false),
    expand:() => setExpanded(true), putAway:() => setExpanded(false),
    get messenger() { return messenger; }, get isOpen() { return open; }, get expanded() { return expanded; },
    get picking() { return picking; }, get released() { return released; }, drawer, menuButton, expandButton:expand, pins, scrim});
}
