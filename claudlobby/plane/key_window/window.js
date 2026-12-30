// The key window's page (#3404). It asks for each step and shows the state that this computer gives back (key_window.py).
// All of it goes on the page as text. What is typed is sent once, and its field is emptied at that moment.
// The window that gives a team its GitHub App (#3403, github_window.py) has views of its own, at the end.
"use strict";
{
const main = document.getElementById("window");
const mark = document.querySelector("meta[name=key-window]");
let token = mark.content;
/** What the window links the team to, if that is what it is for, and the account that its person went to GitHub for. */
const LINK = mark.dataset.link, ACCOUNT = mark.dataset.account;
mark.remove();
/** Whether the key command opened it, on the computer's own screen (key_window_here.py). */
const isHere = location.hostname === "127.0.0.1";
/** The computer that has the keys, and the same where a sentence begins with it. */
const PC = isHere ? "this computer" : location.hostname.split(".")[0], IT = isHere ? "This computer" : PC;
/** Whether GitHub sent the browser here, to an address of its own that has no window without what it brings. */
const isBack = location.pathname === "/key/return";
const isForGithub = Boolean(LINK) || isBack;
const AGAIN = isForGithub ? `To go on, ${isHere ? "run the command again" : "open the window for GitHub in the app again"}.`
  : isHere ? "To add a key, run the command again." : "To add a key, press Add key in the app again.";
document.title = isForGithub ? `Link GitHub on ${PC}` : `Add a key on ${PC}`;

/** What `open` gave: whom the window is for, and which keys it takes. */
let page = null;
/** The step of the last press, whether it is still under way, and the state on the page as text. */
let step = "", isWaiting = false, onPage = "";
const UNCHANGED = LINK ? "Nothing was changed." : "No key was changed.", IS_SAVED = "What you entered is saved.",
  PERHAPS = "It may have been saved. Look at the list of keys and at your bots.";
/** What became of the keys, as far as the page knows, and whether the window has ended. */
let fate = UNCHANGED, isOver = false;
/** Whether the page is on its way to GitHub. It is not over then, and says nothing of an end. */
let isLeaving = false;
/** The next step that the page takes by itself, and whether the one under way is such a one: nobody pressed for it. */
let next = 0, isQuiet = false;

// --- words and elements -----------------------------------------------------------------

/** An element. An object among `rest` has its attributes and its listeners, and text goes in as text. */
function el(tag, ...rest) {
  const node = document.createElement(tag);
  for (const one of rest.flat(Infinity)) {
    if (one instanceof Node || typeof one === "string") node.append(one);
    else for (const [name, value] of Object.entries(one || {})) {
      if (typeof value === "function") node.addEventListener(name, value);
      else if (value !== false) node.setAttribute(name, value === true ? "" : value);
    }
  }
  return node;
}
const DRAWN = {ok: "M5 12.5l4.5 4.5L19 7.5", bad: "M12 7v6M12 17v.01M21 12a9 9 0 1 1-18 0a9 9 0 0 1 18 0", unsure: "M20 12a8 8 0 1 1-16 0a8 8 0 0 1 16 0",
  lock: "M7 11h10a2 2 0 0 1 2 2v5a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2v-5a2 2 0 0 1 2-2M8 11V8a4 4 0 0 1 8 0v3"};
function icon(name) {
  const [svg, path] = ["svg", "path"].map(tag => document.createElementNS("http://www.w3.org/2000/svg", tag));
  for (const [key, value] of Object.entries({class: "icon", viewBox: "0 0 24 24", "aria-hidden": "true"})) svg.setAttribute(key, value);
  path.setAttribute("d", DRAWN[name]);
  svg.append(path);
  return svg;
}
const p = (...rest) => el("p", ...rest), small = (...rest) => p({class: "small"}, ...rest);
const box = (kind, ...rest) => el("div", {class: kind, ...(kind === "failed" ? {role: "alert"} : {})}, ...rest);
const line = (name, ...words) => p({class: name === "bad" ? "state bad" : "state"}, icon(name), el("span", ...words));
const and = all => all.length < 2 ? all.join("") : `${all.slice(0, -1).join(", ")} and ${all.at(-1)}`;
const s = (all, one, more) => all.length === 1 ? one : more;
const each = (all, make) => all.map(make);
const bots = keys => [...new Set(keys.flatMap(key => key.bots))];
const services = key => key.services.map(one => one.title);
/** The service, or the name itself for one that no connector of Claudlobby's describes. */
const called = key => and(services(key)) || key.name;
const sentence = words => words.charAt(0).toUpperCase() + words.slice(1) + (/[.!?]$/.test(words) ? "" : ".");
const button = (words, press, more = {}) => el("button", {type: "button", click: press, ...more}, words);
const go = (...buttons) => el("div", {class: "go"}, ...buttons);
const close = (words, more) => button(words, () => { leave(); window.close(); }, more);
const notNow = () => close("Not now");
/** Words with commands in them, between backticks. */
const marked = words => words.split("`").map((one, at) => at % 2 ? el("code", one) : one);
const hint = words => words ? p(words.startsWith("claudlobby ") ? el("code", words) : marked(sentence(words))) : "";
/** How many there are, and of what. */
const count = keys => `${keys.length} ${keys.every(key => key.kind === "key") ? s(keys, "key", "keys") : s(keys, "value", "keys and values")}`;
const FOOT = () => p({class: "foot"}, icon("lock"),
  el("span", `This window comes from ${PC} itself. ${LINK ? "GitHub gives the App’s key straight to it" : "The key goes straight there"}. The website and the chat can’t see it.`));

/** Whom the keys are for: the team, or one bot of it alone. */
const whose = () => page.bot ? `${page.bot} alone, in ${page.team}` : page.team;

// --- what is asked ----------------------------------------------------------------------

const UNDER_WAY = new Set(["started", "checking", "fetching", "saving", "restarting"]);

/** It takes along nothing that another web app on this computer has left in the browser: the door refuses a request with that. */
async function post(body, more = {}) {
  const answer = await fetch(token ? "/key/window" : "/key/open", {method: "POST", cache: "no-store", credentials: "omit",
    body: JSON.stringify(body),
    headers: {"Content-Type": "application/json", "X-Key-Window": token}, ...more});
  if (answer.status === 403) return {state: "ended"};
  if (answer.status === 400) return {state: "unopened"};
  if (!answer.ok) throw new Error(String(answer.status));
  return answer.json();
}

/** Take a step, and show what comes of it until that is settled. */
async function act(name, given = {}, isBySelf = false) {
  if (isOver) return;
  clearTimeout(next);
  step = name;
  isWaiting = true;
  isQuiet = isBySelf;
  show({state: "started", step});
  let told = await post({step, ...given}).catch(() => null), isSilent = false;
  while (!isOver) {
    // The command that serves a window here is gone when it is silent twice.
    show(told ?? {state: isHere && isSilent ? "ended" : "offline"});
    isSilent = !told;
    if (!isWaiting) return;
    if (!told) await new Promise(done => setTimeout(done, 2000));
    // After a break it is not known what arrived, so the state is asked for whichever it is.
    told = await post({step: "state", seen: told ? told.at : -1}).catch(() => null);
  }
}

/** Take a step without a press, after a while. One that only looks waits until somebody sees the page. */
function later(after, name, given = {}) {
  const take = () => act(name, given, true);
  clearTimeout(next);
  next = setTimeout(() => {
    if (name === "look" && document.visibilityState === "hidden") document.addEventListener("visibilitychange", take, {once: true});
    else take();
  }, after);
}

const begin = () => act("open", LINK ? {again: false} : {});

/** End the window: here at once, and on the computer, which forgets what was typed. A save that has begun goes on. */
function leave() {
  if (isOver) return;
  if (token) post({step: "end"}, {keepalive: true}).catch(() => {});
  if (isLeaving) return void (isOver = true);
  over("This window is closed", fate, "You can close this tab.");
}

/** The last thing that the page says. Nothing typed is left in it. */
function over(title, ...words) {
  isOver = true;
  page = null;
  draw(title, ...each(words, one => p(one)));
}

// --- what is typed ------------------------------------------------------------------------

const PLAIN = {autocomplete: "off", spellcheck: "false", autocorrect: "off", autocapitalize: "off", writingsuggestions: "false"};
const KIND = {key: "Key", address: "Address", value: "Value"};

/** On the computer's own screen: the code shows that the person has its terminal too, and gets the page its token. */
function code(notice) {
  const typed = el("input", {...PLAIN, id: "code", type: "text", input: () => { press.disabled = !typed.value.trim(); },
    keydown: event => event.key === "Enter" && !press.disabled && send()});
  const press = button("Go on", send, {class: "primary", disabled: true});
  async function send() {
    press.disabled = true;  // a second one would be refused, for a code opens once
    const told = await post({code: typed.value}).catch(() => null);
    if (isOver) return;
    if (told?.state === "wrong_code") return code(box("failed", p(el("b", "That isn’t the code.")), p("Look at the terminal, and type it again.")));
    // What the window came to that this code opened, or the command that is gone, only the terminal knows.
    if (!told?.token) return over("This window has ended", "Its code works once, and only while the command runs. The terminal says what came of it.", AGAIN);
    token = told.token;
    begin();
  }
  draw("Type the code from your terminal", p({class: "lead"}, "It’s in the terminal where you ran the command. If you ran none, close this page."), notice,
    el("div", {class: "field"}, el("label", {for: "code"}, "Code"), typed), go(press), small("To stop, press Ctrl-C in the terminal."), FOOT());
  typed.focus();
}

/** The fields for one key and for what is checked with it. Only what the person changed is sent. */
function form(notice) {
  const [first] = page.keys, kind = KIND[first.kind].toLowerCase(), about = first.services.filter(one => one.about);
  const inputs = page.keys.map(key => el("input", {...PLAIN, id: `the-${key.name}`, type: key.is_open ? "text" : "password",
    value: key.now, placeholder: key !== first && key.has_one && !key.now ? "Leave this empty to keep the one there is" : false,
    input: changed, paste: oneLine, drop: oneLine, keydown: event => event.key === "Enter" && !check.disabled && send()}));
  const check = button(`Check the ${kind}`, send, {class: "primary", disabled: true});
  const tooLong = box("failed", p(el("b", "That has more than one line.")),
    p("A key is a single line, so nothing was put in. Copy it again. A key that is a file can’t go in here."));
  tooLong.hidden = true;
  const isNew = (input, at) => input.value !== page.keys[at].now;
  function changed() {
    tooLong.hidden = true;
    check.disabled = !inputs.some(isNew);
  }
  function oneLine(event) {
    const text = (event.clipboardData || event.dataTransfer)?.getData("text") ?? "";
    if (!/[\r\n]/.test(text.trim())) return;
    event.preventDefault();  // a field would join the lines without a word
    tooLong.hidden = false;
  }
  function send() {
    const values = Object.fromEntries(inputs.flatMap((input, at) => isNew(input, at) ? [[page.keys[at].name, input.value]] : []));
    act("enter", {values, shown: page.keys.flatMap(key => key.goes_to)});
  }
  draw(`${first.has_one ? "A new" : first.kind === "address" ? "An" : "A"} ${kind} for ${called(first)}`,
    p({class: "lead"}, `For ${whose()}, on ${PC}.${page.bot ? "" : ` ${and(first.bots)} ${s(first.bots, "uses", "use")} it.`}`),
    notice, reach(first),
    about.length ? el("details", el("summary", "What is this, and where do I get one?"), each(about, one => p(one.about))) : "",
    page.keys.map((key, at) => el("div", {class: "field"}, el("label", {for: inputs[at].id}, KIND[key.kind], " ", el("code", key.name)), inputs[at],
      key === first ? "" : each(key.services.filter(one => one.about), one => small(one.about)),
      key.goes_to.length ? small(`${IT} sends it only to ${and(key.goes_to)}, to check it.`)
        : key === first ? small(`Nothing here can check it, so ${PC} sends it nowhere.`) : "")),
    tooLong, go(check, notNow()), FOOT());
}

/** Who gets it and who does not, where that is not plain. */
function reach(key) {
  return [
    key.from_the_team ? small("A file of your team’s own describes this one, not Claudlobby.") : "",
    key.hides.length ? small(`There is one for ${and(key.hides)} too. ${and(key.bots)} ${s(key.bots, "gets", "get")} this one instead.`) : "",
    key.keep_their_own.length ? small(`${and(key.keep_their_own)} ${s(key.keep_their_own, "has one of its own and keeps", "have one of their own and keep")} it.`) : "",
    key.without_one.length ? small(`${and(key.without_one)} ${s(key.without_one, "has", "have")} an empty line for it, and so ${s(key.without_one, "gets", "get")} none.`) : ""];
}

/** One box for several keys. The computer reads the text, whichever way it is written. */
function paper(notice) {
  const empty = `# ${page.bot ? `${page.bot} in ${page.team}` : page.team}\n${page.keys.map(key => `${key.name}:\n`).join("")}`;
  const text = el("textarea", {...PLAIN, id: "text", "aria-describedby": "how"});
  const read = button("Go on", send, {class: "primary", disabled: true});
  text.value = empty;
  text.addEventListener("input", () => { read.disabled = text.value.trim() === empty.trim() || !text.value.trim(); });
  function send() {
    act("paste", {text: text.value});
  }
  draw("Paste several keys", p({class: "lead"}, `For ${whose()}, on ${PC}.`), notice,
    el("form", {autocomplete: "off", submit: event => event.preventDefault()}, el("div", {class: "field"},
      el("label", {for: "text"}, "One key per line"), text,
      small({id: "how"}, "Fill in the names your bots need, or paste your own list. YAML, TOML and .env all work. A line without a value changes nothing."))),
    small("Anyone who sees this screen can read what you paste."), go(read, notNow()), FOOT());
}

const enter = notice => page.key ? form(notice ?? "") : paper(notice ?? "");

// --- what was left out ----------------------------------------------------------------------

/** One that was left out: by its name, or by its line's number, since the line's text can be a key. */
function leftOut(one) {
  const [first, last] = [one.lines?.[0], one.lines?.at(-1)];
  const where = one.name ?? (one.lines.length === 1 ? `Line ${first}` : one.lines.length === 2 || one.why === "different values for one name"
    ? `Lines ${and(one.lines.map(String))}` : `Lines ${first} to ${last}`);
  return el("li", p(el("b", where), one.name && one.lines ? ` (line ${first})` : "", `: ${sentence(one.why)}`),
    one.detail ? small(one.detail) : "",
    one.keys ? small(`${and(one.bots)} would send the saved ${and(one.keys)} there. The command does that, and asks you first: `, el("code", one.command)) : "");
}
const inOrder = all => [...all].sort((one, other) => (one.lines?.[0] ?? 0) - (other.lines?.[0] ?? 0));
const left = state => state.left?.length ? [p(el("b", "Left out")), el("ul", {class: "rows"}, each(inOrder(state.left), leftOut))] : "";

/** A service's no to what was typed, or to what is checked with it. */
function theirNo(one) {
  const key = page.keys.find(key => key.name === one.name), what = one.name === page.key ? `that ${KIND[key.kind].toLowerCase()}` : one.name;
  return [p(el("b", `${called(key)} refuses ${what}.`)), one.detail ? small(one.detail) : ""];
}

function refused(state) {
  const said = state.left ?? [];
  enter(box("failed", state.why ? [p(el("b", sentence(state.why))), hint(state.hint)]
    : !said.length ? p(el("b", "There is no key in that."))
    : page.key && said.every(one => one.why === "its service refuses it") ? each(said, theirNo)
    : el("ul", {class: "rows"}, each(inOrder(said), leftOut)),
    p("Nothing was saved. Enter it again, or get a new one.")));
}

// --- each state ----------------------------------------------------------------------------

const TOLD = {works: ["ok", "accepts it"], lacks_permission: ["bad", "accepts it, but it can’t do all that the bots need"],
  rejected: ["bad", "refuses it"], no_answer: ["unsure", "didn’t answer, so it isn’t known whether it works"], missing: ["unsure", "wasn’t asked"]};

/** What a service said. An answer can be about a key that is saved already and is checked with this one. */
function answer(one, key, typed) {
  const [sign, words] = TOLD[one.result] ?? ["unsure", "didn’t say whether it works"];
  const about = one.key === key.name ? "" : typed.has(one.key) ? ` (${one.key})` : ` (the saved ${one.key})`;
  return [line(sign, `${one.service} ${words}${about}.`), one.result !== "works" && one.detail ? small(one.detail) : ""];
}
const works = key => key.answers.length > 0 && key.answers.every(one => one.result === "works");

/** One key of several, or the only one, with what is to be said of it below. */
const row = (key, ...rest) => el("li", p(el("b", called(key)), " ", called(key) === key.name ? "" : el("code", key.name)), ...rest,
  key.cut ? line("bad", "Everything after # was left out. If the key has a # in it, put the key in quotes.") : "");

const newAddress = keys => keys.filter(key => key.kind === "address" && !key.saved_already && !key.is_found).map(key =>
  box("told", p(el("b", "A new address: "), key.shown), p(`${and(key.bots)} ${s(key.bots, "sends", "send")} the key there from now on. Go on only if you know it.`)));

function found(state, notice) {
  const {keys} = state;
  draw(state.changed ? "Something changed since the check" : page.key ? "Look where it goes" : `${count(keys)} found`,
    p({class: "lead"}, `For ${whose()}, on ${PC}.`), notice,
    state.changed ? p("So nothing was saved. Look at it, and check it again.") : "",
    p(`Next, ${PC} asks each service whether its key works. Each one goes only to the address that stands with it.`),
    el("ul", {class: "rows"}, each(keys, key => row(key, p(`${KIND[key.kind]} ${key.shown}, for ${and(key.bots)}.`),
      key.goes_to.length ? p(`Goes to ${and(key.goes_to)}.`) : small("Nothing here can check it, so it is sent nowhere."),
      key.replaces && !key.saved_already ? small("It takes the place of the one there is.") : "", reach(key)))),
    newAddress(keys), left(state),
    go(button("Check", () => act("check", {number: state.number}), {class: "primary"}),
      button(page.key ? "Enter it again" : "Paste again", () => enter()), notNow()), FOOT());
}

function choose(state, notice) {
  const take = option => () => act("choose", {number: state.number, option});
  draw("Which one should your bots use?", notice, p(`This key reaches more than one. Your choice is saved with it, as ${and(state.names)}.`),
    go(...state.options.map((words, at) => button(words, take(at))), button("None of these", take(null)), notNow()), FOOT());
}

function restarts(state) {
  const {now, left_alone, stopping, not_running} = state.restarts;
  return [
    now.length ? p(`Saving restarts ${and(now)}. ${s(now, "It stops for a moment and goes", "They stop for a moment and go")} on in the same conversation.`) : "",
    left_alone.length ? p(`${and(left_alone)} ${s(left_alone, "is", "are")} left alone for now, and ${s(left_alone, "gets", "get")} it at the next restart after that.`) : "",
    stopping.length ? p(`${and(stopping)} ${s(stopping, "is", "are")} being stopped, and ${s(stopping, "gets", "get")} it at the next start.`) : "",
    not_running.length ? p(`${and(not_running)} ${s(not_running, "isn’t", "aren’t")} running, and ${s(not_running, "gets", "get")} it at the next start.`) : ""];
}

function checked(state, notice) {
  const {keys} = state, [only] = keys, isOne = keys.length === 1, {now} = state.restarts;
  const typed = new Set(keys.map(key => key.name)), good = keys.filter(works), fresh = keys.filter(key => !key.saved_already);
  const isUnsure = keys.some(key => key.answers.some(one => !(one.result in TOLD) || TOLD[one.result][0] === "unsure"));
  const what = isOne ? `this ${KIND[only.kind].toLowerCase()}` : "";
  const press = fresh.length ? isOne ? "Save" : fresh.length === 1 ? "Save this one" : `Save these ${fresh.length}` : now.length ? `Restart ${and(now)}` : "";
  draw(!fresh.length ? s(keys, `This ${KIND[only.kind].toLowerCase()} is saved already`, "These are saved already")
      : !isOne ? good.length < keys.length ? `${good.length} of ${keys.length} are known to work` : keys.length === 2 ? "Both work" : `All ${keys.length} work`
      : works(only) ? `${called(only)} accepts ${what}` : only.answers.length ? "Look at this before you save" : `Nothing here can check ${what}`,
    p({class: "lead"}, `For ${whose()}, on ${PC}.${fresh.length ? " Nothing is saved yet." : ""}`), notice,
    el("ul", {class: "rows"}, each(keys, key => row(key,
      p(`${KIND[key.kind]} ${key.shown}, for ${and(key.bots)}.${key.saved_already && fresh.length ? " It is there already." : ""}`),
      each(key.answers, one => answer(one, key, typed)),
      key.answers.length ? "" : line("unsure", key.untested ? `Not checked: ${sentence(key.untested)}` : "Nothing here can check it."), reach(key)))),
    left(state), restarts(state), small(`Kept in a file on ${PC} that only the bots’ account can open.`), newAddress(keys),
    go(press ? button(press, () => act("save", {number: state.number}), {class: "primary"}) : "",
      isUnsure ? button("Check again", () => act("check", {number: state.number})) : "",
      press ? notNow() : close("Close this window", {class: "primary"})), FOOT());
}

const STANDS = {
  new: ["ok", "has it"],
  own: ["ok", "keeps the one of its own"],
  old: ["unsure", "still runs with the old one, and gets this one at its next restart"],
  none: ["unsure", "runs without one, and gets it at its next restart"],
  another: ["unsure", "runs with a different one, and gets this one at its next restart"],
  not_running: ["unsure", "isn’t running, and gets it when it starts"],
  not_known: ["unsure", "couldn’t be looked at, so what it runs with isn’t known"]};

function stands(one) {
  if (one.reads === "no_key") return line("bad", `${one.bot} gets none: its own line for it is empty.`);
  const isShort = ["old", "none", "another"].includes(one.runs_with);
  const [sign, words] = one.reads === "own_value" ? STANDS.own
    : one.stopping && isShort ? ["unsure", "is being stopped, and gets it at its next start"]
    : one.restarted && isShort && !one.problem ? ["bad", "was restarted and still runs without it, so one of its own files gives it something else"]
    : STANDS[one.runs_with];
  return [line(sign, `${one.bot} ${words}.`), one.problem ? small(`Its restart said: ${sentence(one.problem)}`) : ""];
}

function oldOne(key) {
  if (key.keep_the_old_one === null) return "";
  const which = key.old.length ? `, ${s(key.old, "the one", "those")} ${and(key.old)}` : "";
  if (key.keep_the_old_one.length) {
    return el("details", el("summary", `Keep the old key for now${which}`), el("ul", each(key.keep_the_old_one, why => el("li", sentence(why)))));
  }
  return [p(`No bot here has the old key any more${which}. If nothing else uses it, you can delete it at ${called(key)}.`),
    key.not_looked_in.length ? small(`${IT} couldn’t look at: ${key.not_looked_in.join("; ")}.`) : ""];
}

function saved(state) {
  const {keys} = state;
  draw(keys.length === 1 ? "Saved" : `${count(keys)} saved`, p({class: "lead"}, `For ${whose()}, on ${PC}. A key is never shown again, here or anywhere else.`),
    el("ul", {class: "rows"}, each(keys, key => row(key, each(key.standing, stands), oldOne(key), each(key.gaps, one => small(one))))), left(state),
    go(close("Close this window", {class: "primary"})), FOOT());
}

/** Something that ends here, with a way to begin again. */
function stopped(title, ...words) {
  draw(title, ...words, go(button("Try again", begin, {class: "primary"}), notNow()), FOOT());
}
/** What the process ended with. The app's window can begin another one, and the command's ends with it. */
const gone = (title, words) => isHere ? over(title, words, AGAIN) : stopped(title, p(words));
const working = (title, ...words) => draw(title, el("div", {class: "busy"}), el("div", {role: "status"}, ...each(words, one => p(one))), FOOT());

const VIEWS = {
  ready: state => { page = state; enter(); },
  started: () => step === "save" ? working("Saving…") : working("One moment…", step === "open" ? "" : "Nothing is saved yet."),
  checking: () => working("Asking whether it works…", `${IT} asks the service. Nothing is saved yet.`),
  saving: () => working("Saving…"),
  restarting: state => working("Saved", `${state.bot} restarts with it now.`),
  offline: () => working(`No answer from ${PC}`, step === "save" ? `${fate} This window goes on asking.` : `This window goes on asking.${isHere ? "" : " Is Tailscale on, and the computer awake?"}`),
  found, choose, checked, saved, refused,
  closed: state => draw("This window can’t take it", ...each(state.left ?? [], one => p(el("b", one.name), `: ${sentence(one.why)}`)),
    state.why ? p(sentence(state.why)) : "", hint(state.hint), go(close("Close this window", {class: "primary"})), FOOT()),
  failed: state => {
    const more = [small(sentence(state.why)), state.hint ? p("This says more, in a terminal: ", el("code", state.hint)) : ""];
    if (state.is_saved) draw("Saved, but something went wrong after that", p(`It is in its file. ${IT} couldn’t say how the bots stand.`), ...more, go(close("Close this window", {class: "primary"})), FOOT());
    else stopped("Something went wrong", p("Nothing was saved."), ...more);
  },
  lost: state => gone("It stopped before the end", state.may_be_saved ? fate : "Nothing was saved."),
  forgotten: () => gone("What you typed is forgotten", `${IT} keeps it for 15 minutes, and nothing was saved in that time.`),
  unopened: () => stopped(`${IT} didn’t get that`, p("Nothing was changed.")),
  busy: () => again("Other key windows are in use", `${IT} takes only a few at a time. Close another one, or try again in a few minutes.`),
  too_long: () => again("That is too long", "None of it was read. Paste fewer keys at a time."),
  not_now: state => again(`${IT} can’t do that right now`, "It may be updating itself. Try again in a minute.", state.before),
  ended: () => over("This window has ended", fate, AGAIN),
};

/** The view that a press came from, with why nothing came of it. What was typed is gone, so that is asked for again. */
function again(title, why, before) {
  const typed = step === "enter" || step === "paste";
  const notice = box("failed", p(el("b", `${title}.`)), p(`${why} Nothing was saved${typed ? ", and what you typed is gone" : ""}.`));
  if (!page) stopped(title, p(why));
  else if (typed || !["found", "choose", "checked"].includes(before?.state)) enter(notice);
  else VIEWS[before.state](before, notice);
}

/** Put a new view on the page. What was typed leaves its field first, whatever becomes of the field. */
function draw(title, ...rest) {
  for (const field of main.querySelectorAll("input, textarea")) field.value = "";
  main.replaceChildren(el("h1", {tabindex: "-1"}, title), ...rest.flat(Infinity).filter(Boolean));
  main.firstChild.focus({preventScroll: true});
  scrollTo(0, 0);
}

function show(state) {
  isWaiting = UNDER_WAY.has(state.state) || state.state === "offline";
  if (LINK) return showLink(state);
  const text = JSON.stringify(state);
  if (text === onPage) return;
  onPage = text;
  // What came of a save is known once the computer has said so. Until then, and when it can't say, it may be there.
  if (state.is_saved) fate = IS_SAVED;
  else if (fate !== IS_SAVED) fate = step === "save" && (isWaiting || state.state === "ended" || state.may_be_saved) ? PERHAPS : UNCHANGED;
  (VIEWS[state.state] ?? VIEWS.unopened)(state, "");
}

// --- a GitHub App for the team ------------------------------------------------------------------

/** What the person asked for, the App as it was last looked at, and whether they want another one in its place. */
let wish = {account: ACCOUNT, workflows: false}, its = null, isAnew = false;
const LOOK_AGAIN_MS = 5000;
const APP_IS_SAVED = "The App is saved. Open the window again to see how it stands.",
  KEY_IS_GONE = "The key of the new App was not saved, and it is gone with this window. GitHub gives it to nobody again. On the App’s page it can make another one.",
  MAY_BE_THERE = "Don’t delete an App at GitHub yet. If one is saved here, the window shows it when you open it again. Once the window has shown whether one is saved, you can delete any other new one for this team at GitHub: it can’t be used here.";

/** What came of it as far as the page knows. An App at GitHub without its key here is of no use, so that is never kept quiet. */
function fateOfLink(state) {
  const was = state.before ?? state;
  if (was.state === "unsaved") return KEY_IS_GONE;
  if (["made", "keep"].includes(step) && (!was.is_saved || ["fetching", "not_made"].includes(was.state))) return MAY_BE_THERE;
  return was.is_saved || step === "look" ? APP_IS_SAVED : UNCHANGED;
}

function showLink(state) {
  const {at, ...said} = state, text = JSON.stringify(said);  // `at` is another one each time
  if (state.state === "started" && isQuiet) return;
  fate = fateOfLink(state);
  const view = OF_GITHUB[state.state] ?? OF_GITHUB.unopened, isNew = text !== onPage;
  // These two have the page ask again, whether they have something new or not.
  if (!isNew && view !== OF_GITHUB.waits && view !== held) return;
  onPage = text;
  view(state, isNew);
}

/** Another page, in a tab of its own. Every one of them is GitHub's. */
const out = (address, words, more = {}) => address.startsWith("https://github.com/")
  ? el("a", {href: address, target: "_blank", rel: "noopener noreferrer", ...more}, words) : el("code", address);
const forTeam = ({team}) => p({class: "lead"}, `For ${team}, on ${PC}.`);
const command = state => state.command ? p(el("code", state.command)) : "";

/** Before GitHub: for which account, and what the App may do there. */
function asks(state, notice) {
  page = state;
  const account = el("input", {...PLAIN, id: "account", type: "text", value: wish.account || state.accounts[0] || "",
    input: () => { press.disabled = !account.value.trim(); }, keydown: event => event.key === "Enter" && !press.disabled && send()});
  const workflows = el("input", {id: "workflows", type: "checkbox"});
  const press = button("Go on at GitHub", send, {class: "primary", disabled: !account.value});
  workflows.checked = wish.workflows;
  function send() {
    wish = {account: account.value.trim(), workflows: workflows.checked};
    act("go", {...wish, kind: null});
  }
  draw(`Give ${state.team} its own name on GitHub`, p({class: "lead"}, `On ${PC}.`), notice,
    p("GitHub calls this an App. Your bots work and sign with its name, and only in the repositories that you choose there."),
    its?.app ? p(`${its.app.name} stays saved until the new one is there. Then delete it: `, out(its.app.page, "its page at GitHub"), ".") : "",
    el("div", {class: "field"}, el("label", {for: "account"}, "Whose repositories?"), account,
      small("The name of the person or the organization at GitHub."),
      state.accounts.length > 1 ? small(`${state.team} works on repositories of ${and(state.accounts)}. One App reaches those of one account.`) : ""),
    el("details", el("summary", "What may it do there?"),
      el("ul", each(state.asks, one => el("li", `${one.name}: ${one.level === "read" ? "read" : "read and write"}, ${one.why}`)))),
    el("label", {class: "tick", for: "workflows"}, workflows, el("span", "Let bots change the files of GitHub Actions",
      small("Such a file can read the repository’s secrets."))),
    state.bots.length ? p(`${and(state.bots)} ${s(state.bots, "is", "are")} to use an App already. ${s(state.bots, "It gets", "They get")} this one, and ${s(state.bots, "restarts", "restart")} once it has its repositories.`) : "",
    state.hides.length ? small(`There is one for ${and(state.hides)} too. ${state.team} gets this one instead.`) : "",
    state.missing.length ? box("told", p(`${and(state.missing)} is not on ${PC}. The bots need it for their work at GitHub.`)) : "",
    small(`Sign in to GitHub in this browser first. For an organization you have to be one of its owners. GitHub gives the App’s key only once, so ${PC} saves it at once, in a file that only the bots’ account can open.`),
    go(press, notNow()), FOOT());
}

/** To GitHub's own page, with the form filled in. What brings the browser back goes along in the address. */
async function depart({account, address, form}) {
  working("To GitHub…");
  const told = await post({step: "away", account}).catch(() => null);
  if (isOver) return;
  if (told?.state !== "away") return show(told ?? {state: "unopened"});
  const sent = el("form", {method: "post", action: `${address}?state=${encodeURIComponent(told.back)}`},
    el("input", {type: "hidden", name: "manifest", value: JSON.stringify({...form, redirect_url: `${location.origin}/key/return`})}));
  function send() {
    isLeaving = true;
    sent.submit();
  }
  draw("To GitHub…", p("GitHub shows the App with everything filled in. Confirm it there, and you come back here."), sent,
    go(button("If nothing happens, press here", send)), FOOT());
  send();
}

/** The App is saved, and nobody chose its repositories yet. */
function waits(state, notice) {
  const {app} = state;
  its = state;
  if (!app && !state.why) return working("One moment…", "Asking GitHub how the App stands.");
  const isNotTheirs = state.wanted_for ? box("failed", p(el("b", `${app.name} belongs to ${app.owner}, not to ${state.wanted_for}.`)),
    p(`So it can’t reach repositories of ${state.wanted_for}. Start again, signed in to GitHub as somebody who can make one there.`)) : "";
  draw(!app ? "The App is saved" : state.suspended.length ? `${app.name} is suspended` : "Choose its repositories", forTeam(state), notice, isNotTheirs,
    !app ? [p(`GitHub didn’t say how it stands: ${sentence(state.why)}`), hint(state.hint)]
      : state.suspended.length ? p(`GitHub stopped it for ${and(state.suspended)}. Lift that in the settings there, under the installed Apps.`)
      : [p(`${app.name} is there, and its key is on ${PC}. Now say at GitHub which repositories it may work in.`),
        state.of_others.length ? small(`It can’t reach ${and(state.of_others)}, which ${s(state.of_others, "doesn’t", "don’t")} belong to ${app.owner}.`) : "",
        small("When GitHub says that an owner has to approve it, you can close this window until they did.")],
    p({role: "status"}, "This page sees by itself when that is done."), each(state.gaps ?? [], one => small(one)),
    go(app && !state.suspended.length ? out(app.install_page, "Choose at GitHub", {class: "primary"}) : "",
      state.can_begin_again && app ? button(state.wanted_for ? "Start again" : "Make another App instead", anew) : "", close("Close")), FOOT());
}
/** A press while the page is looking comes right after that: the computer takes one step at a time. */
function anew() {
  isAnew = true;
  working("One moment…");
  if (!isWaiting) later(0, "open", {again: true});
}

function linked(state) {
  const {app, repositories, restarts} = state, more = repositories.length - 10;
  const alone = [...restarts.now, ...restarts.left_alone], down = [...restarts.stopping, ...restarts.not_running];
  const steps = [];  // lines that begin with a space are for the settings file, and stay as they are
  for (const one of state.next) if (one.startsWith(" ") && Array.isArray(steps.at(-1))) steps.at(-1).push(one); else if (one) steps.push(one.startsWith(" ") ? [one] : one);
  draw(`${app.name} is linked`, forTeam(state),
    line("ok", repositories.length ? `It reaches ${repositories.length} ${s(repositories, "repository", "repositories")} of ${state.account}: ${and(more > 0 ? [...repositories.slice(0, 10), `${more} more`] : repositories)}.`
      : `It is on ${state.account}, and reaches no repository there.`),
    state.not_reached.length ? line("unsure", `${and(state.not_reached)} ${s(state.not_reached, "is", "are")} not among them, and ${state.team} works there. Add ${s(state.not_reached, "it", "them")} `, out(app.install_page, "at GitHub"), ".") : "",
    state.lacks.length ? [each(state.lacks, one => line("bad", `It lacks ${one}.`)), p("Add that on ", out(app.page, "the App’s page"), `, then approve it for ${state.account}.`)] : "",
    each(Object.entries(state.restarted), ([bot, problem]) => problem ? line("bad", `${bot} was not restarted: ${sentence(problem)}`) : line("ok", `${bot} was restarted with it.`)),
    alone.length ? line("unsure", `${and(alone)} ${s(alone, "gets", "get")} it at the next restart.`) : "",
    down.length ? line("unsure", `${and(down)} ${s(down, "gets", "get")} it at the next start.`) : "",
    each(state.gaps, one => small(one)),
    each(steps, one => typeof one === "string" ? p(marked(one)) : el("pre", one.join("\n"))),
    go(close("Close this window", {class: "primary"})), FOOT());
}

/** The new App can be of no use now. Which one is saved is shown first, so that nobody deletes that one. */
function notMade(state) {
  const why = [p(sentence(state.why)), hint(state.hint)];
  if (state.is_saved) draw("No key came for that App", forTeam(state), ...why, p(`${PC} has an App for this team, and that one stays as it is. Look at it first: another one that GitHub has for this team can’t be used here, and you can delete it there.`),
    go(button("See the one that is saved", begin, {class: "primary"}), close("Close")), FOOT());
  else draw("No key came for the App", forTeam(state), ...why, p("Nothing was changed here. But GitHub may have made the App, and without its key it is of no use. You find it there in the settings of the account, under Developer settings, GitHub Apps. Delete it, and start again."),
    p("Or have GitHub make a key for it on its page, and give that to this command:"), command(state), go(button("Start again", begin, {class: "primary"}), notNow()), FOOT());
}

function unsaved(state, notice) {
  draw("The key isn’t saved yet", forTeam(state), notice, box("failed", p(sentence(state.why)), hint(state.hint)),
    p(`GitHub gives it only once. ${IT} still has it, for 15 minutes or until this window closes.`),
    go(button("Save it again", () => act("keep"), {class: "primary"}), close("Close, and lose the key")),
    small("If it is lost, have GitHub make another key on the App’s page, and give that to this command:"), command(state), FOOT());
}

/** The computer took nothing of the last step, as when an update holds it up. What can wait is asked for again by itself. */
function held(state, isNew) {
  const {before} = state, words = `${IT} is busy just now, maybe with an update.`, notice = box("told", p(words));
  if (step === "made") {
    if (isNew) working("GitHub made the App", `${words} It fetches the App’s key as soon as it can. Leave this page open.`);
    later(LOOK_AGAIN_MS, "made", wish.made);
  } else if (step === "look" && its) {
    if (isNew) waits(its, notice);
    later(LOOK_AGAIN_MS, "look");
  } else if (before?.state === "unsaved") unsaved(before, notice);
  else if (page) asks(page, box("failed", p(el("b", words)), p("Nothing was changed. Try again in a minute.")));
  else stopped("Not just now", p(words), p("Nothing was changed. Try again in a minute."));
}

const OF_GITHUB = {
  ready: state => {
    isAnew = false;
    asks(state, state.why ? box("failed", p(el("b", sentence(state.why))), hint(state.hint)) : "");
  },
  which: state => draw(`Is ${state.account} a person or an organization?`, forTeam(state), p("GitHub has a page for each, and it didn’t say."),
    go(...[["A person", "person"], ["An organization", "organization"]].map(([words, kind]) => button(words, () => act("go", {...wish, account: state.account, kind}))), notNow()), FOOT()),
  go: depart,
  started: () => step === "made" ? OF_GITHUB.fetching() : step === "keep" ? working("Saving…") : working("One moment…"),
  fetching: () => working("Fetching the key…", `GitHub made the App. Its key comes straight to ${PC}.`),
  saving: () => working("Saving…"),
  restarting: state => working("Saved", `${state.bot} restarts with it now.`),
  offline: () => working(`No answer from ${PC}`, `This window goes on asking.${isHere ? "" : " Is Tailscale on, and the computer awake?"}`),
  waits: (state, isNew) => {
    if (isAnew && state.can_begin_again) return later(0, "open", {again: true});
    const isTold = Boolean(state.app || state.why);
    if (isNew || isAnew && isTold) waits(state, "");
    if (isTold) isAnew = false;  // it is on an account by now, or GitHub doesn't say
    later(isTold ? LOOK_AGAIN_MS : 0, "look");
  },
  linked,
  not_made: notMade,
  unsaved: state => unsaved(state, ""),
  closed: state => draw("This window can’t go on", forTeam(state), p(sentence(state.why)), hint(state.hint),
    p(fate), go(close("Close this window", {class: "primary"})), FOOT()),
  failed: state => stopped("Something went wrong", small(sentence(state.why)), p(fate)),
  lost: () => gone("It stopped before the end", fate),
  // Nothing that was typed is lost with it, but for a key that was not saved. So the page goes on by itself.
  forgotten: state => state.before?.state === "unsaved" || isHere ? gone("It waited for 15 minutes", fate) : later(0, "open", {again: false}),
  busy: held,
  not_now: held,
  unopened: held,
  too_long: held,
  ended: () => over("This window has ended", fate, AGAIN),
};

/** GitHub sent the browser back. Its code is for one use, so it leaves the address before anything else: a page that is loaded
    again, or found among the visited ones, asks for nothing. */
function comeBack() {
  const code = new URLSearchParams(location.search).get("code");
  history.replaceState(null, "", location.pathname);
  if (!token) return over("This page opens once", MAY_BE_THERE, AGAIN);
  wish.made = {code, account: ACCOUNT};
  act("made", wish.made);
}

// --- the page comes and goes -------------------------------------------------------------------

addEventListener("pagehide", leave);
// One that the browser shows again from its memory has ended when it went away.
addEventListener("pageshow", event => event.persisted && over("This window has ended", AGAIN));
if (isBack) comeBack();
else if (token) begin();
else if (isHere) code("");
else over("This link no longer opens the window", "Each link works once, and only for a moment. Press the button in the app again.");
}
