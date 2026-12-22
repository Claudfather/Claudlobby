// The Bots tab's cards: each bot in the team chosen, in plain words. Read only: nothing here edits, stores or starts
// anything. It reads the inventory the view already reads (/api/inventory, the computer's read-inventory) for one team,
// only while the Bots tab shows, at most once a minute, and draws for each bot its role, what it does, the model it
// runs on, whether auto mode is on, and what it is told (its own paragraph, behind Show all when it is long). The role
// and model words are the starter team's (plane/team_words.py, kept equal through tests/fixtures/bot-words.json).
// Every string is set with textContent, so nothing read from the computer can become markup. It imports nothing.
export const BOT_TEXT = Object.freeze({
  told:'What it’s told', showAll:'Show all', showLess:'Show less',
  runsOn:model => `Runs on ${model}`,
  autoOn:'Auto mode on', autoOff:'Auto mode off', promptsSkipped:'Permission prompts skipped',
  unread:'Couldn’t read this team’s bots just now.'});
// Each role's title and its line that rests on no rule (team_words.ROLES): a running team's view reads no rules.
export const ROLES = Object.freeze({
  lead:Object.freeze(['Lead', 'Takes your requests, plans the work, hands it out and reports back to you.']),
  engineer:Object.freeze(['Engineer', 'Does the work in your project and reports it to the lead.']),
  reviewer:Object.freeze(['Reviewer', 'Checks each piece of work on its own before the lead calls it done.'])});
export const UNKNOWN_LINE = 'A member of your team.';
export const MODELS = Object.freeze([['mythos', 'Claude Mythos'], ['fable', 'Claude Fable'], ['opus', 'Claude Opus'], ['sonnet', 'Claude Sonnet'],
  ['haiku', 'Claude Haiku']]);
export const MODEL_DEFAULT = 'Claude';
export const modelWords = model => MODELS.find(([key]) => String(model ?? '').toLowerCase().includes(key))?.[1] ?? MODEL_DEFAULT;
const titleCase = id => { const text = id.replace(/[_-]/g, ' ').trim(); return text.slice(0, 1).toUpperCase() + text.slice(1); };
const modeWords = mode => mode == null ? null : mode === 'auto' ? BOT_TEXT.autoOn
  : ['bypassPermissions', 'dangerously_skip'].includes(mode) ? BOT_TEXT.promptsSkipped : BOT_TEXT.autoOff;

const BOTS_MAX = 64, MISSION_MAX = 4000, EXCERPT = 180, STALE_MS = 60000, RETRY_MS = 10000;
const BOT_ID = /^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$/; // a bot's name, as the team file allows it
const plainObject = value => !!value && typeof value === 'object' && !Array.isArray(value);
const string = value => typeof value === 'string' ? value : null;
// The inventory answer's bots, in plain words, the lead first and then the rest by name; null for an answer this view
// cannot use (nothing is drawn from it). Only the fields shown are read; the alias gives the bot's name only. One odd
// field never blanks the team: a paragraph past MISSION_MAX is cut there, and a value of the wrong kind is left out.
export function inventoryBots(env) {
  if (!plainObject(env) || env.state !== 'ok' || !plainObject(env.data) || !Array.isArray(env.data.bots) || env.data.bots.length > BOTS_MAX) return null;
  const bots = [], ids = new Set();
  for (const b of env.data.bots) {
    if (!plainObject(b) || typeof b.alias !== 'string' || b.alias.length > 200) return null;
    const id = b.alias.slice(b.alias.lastIndexOf('/') + 1);
    if (!BOT_ID.test(id) || ids.has(id)) return null;
    ids.add(id);
    const [title, line] = ROLES[id] ?? [titleCase(id), UNKNOWN_LINE];
    bots.push({id, title, line, model:modelWords(string(b.model)), mode:modeWords(string(b.permissions_mode)),
      mission:string(b.mission)?.trim().slice(0, MISSION_MAX) || null, lead:!b.reports_to});
  }
  return Object.freeze(bots.sort((a, b) => b.lead - a.lead || a.id.localeCompare(b.id)).map(({lead, ...bot}) => Object.freeze(bot)));
}
// The first EXCERPT characters, cut at a space, or the whole paragraph when it is short.
const excerpt = text => text.length <= EXCERPT ? null : text.slice(0, Math.max(text.lastIndexOf(' ', EXCERPT), 1)) + '…';

// read(fleet): the inventory envelope for one team (a promise). now: the clock, for the once-a-minute read.
export function createTeamBots({document, read, now = Date.now}) {
  const make = (tag, className, text) => { const node = document.createElement(tag); node.className = className; if (text !== undefined) node.textContent = text; return node; };
  const element = make('section', 'bot-cards'); element.hidden = true;
  element.setAttribute('aria-label', 'About each bot');
  const list = make('ul', 'bot-cards-list'); list.setAttribute('role', 'list');
  const unread = make('p', 'bot-cards-line', BOT_TEXT.unread); unread.setAttribute('role', 'status');
  element.append(list, unread);
  // fleet: the team shown; bots: its last usable answer; failed: its last read failed; readAt: when it was last asked
  // for (a read out stays the only one for a minute; a failed one is tried again after RETRY_MS); open: the bots whose
  // whole paragraph shows.
  let fleet = null, bots = null, failed = false, readAt = -Infinity, generation = 0, disposed = false;
  const open = new Set();
  function card(b) {
    const item = make('li', 'bot-card-about');
    const meta = [BOT_TEXT.runsOn(b.model), b.mode].filter(Boolean).join(' · ');
    item.append(make('h3', 'bot-card-title', b.title), make('p', 'bot-card-line', b.line), make('p', 'bot-card-meta', meta));
    if (b.mission) {
      const short = excerpt(b.mission);
      const told = make('div', 'bot-card-told'), text = make('p', 'bot-card-told-text');
      told.append(make('p', 'bot-card-told-title', BOT_TEXT.told), text);
      // Show all and Show less change this card in place, so the button keeps the focus.
      const paint = toggle => {
        const whole = !short || open.has(b.id);
        text.textContent = whole ? b.mission : short;
        if (toggle) { toggle.textContent = whole ? BOT_TEXT.showLess : BOT_TEXT.showAll; toggle.setAttribute('aria-expanded', String(whole)); }
      };
      const toggle = short ? make('button', 'pill ghost bot-card-more') : null;
      if (toggle) {
        toggle.type = 'button';
        toggle.addEventListener('click', () => { if (open.has(b.id)) open.delete(b.id); else open.add(b.id); paint(toggle); });
        told.append(toggle);
      }
      paint(toggle);
      item.append(told);
    }
    return item;
  }
  function draw() {
    element.hidden = fleet === null || (bots === null && !failed);
    unread.hidden = bots !== null || !failed;
    list.hidden = bots === null;
    list.replaceChildren(...(bots ?? []).map(card));
  }
  async function ask(team) {
    const ticket = ++generation;
    readAt = now();
    let value = null;
    try { value = inventoryBots(await read(team)); } catch { value = null; }
    if (disposed || ticket !== generation || team !== fleet) return;
    if (value) { bots = value; failed = false; } else { failed = true; readAt = now() - STALE_MS + RETRY_MS; }
    draw();
  }
  return Object.freeze({element,
    // shown: the Bots tab shows. team: the team chosen ('all', or none, draws nothing).
    refresh({fleet:team, shown}) {
      if (disposed || !shown) return;
      const next = typeof team === 'string' && team && team !== 'all' ? team : null;
      if (next !== fleet) { fleet = next; bots = null; failed = false; open.clear(); readAt = -Infinity; ++generation; draw(); }
      if (fleet === null || now() - readAt < STALE_MS) return;
      void ask(fleet);
    },
    dispose() { disposed = true; element.remove?.(); }});
}
