// The key window's page (#3404). It asks for each step and shows the state that this computer gives back (key_window.py).
// All of it goes on the page as text. What is typed is sent once, and its field is emptied at that moment.
"use strict";
{
const main = document.getElementById("window");
const mark = document.querySelector("meta[name=key-window]");
let token = mark.content;
mark.remove();
/** Whether the key command opened it, on the computer's own screen (key_window_here.py). */
const isHere = location.hostname === "127.0.0.1";
/** The computer that has the keys, and the same where a sentence begins with it. */
const PC = isHere ? "this computer" : location.hostname.split(".")[0], IT = isHere ? "This computer" : PC;
const AGAIN = isHere ? "To add a key, run the command again." : "To add a key, press Add key in the app again.";
document.title = `Add a key on ${PC}`;

/** What `open` gave: whom the window is for, and which keys it takes. */
let page = null;
/** The step of the last press, whether it is still under way, and the state on the page as text. */
let step = "", isWaiting = false, onPage = "";
const UNCHANGED = "No key was changed.", IS_SAVED = "What you entered is saved.",
  PERHAPS = "It may have been saved. Look at the list of keys and at your bots.";
/** What became of the keys, as far as the page knows, and whether the window has ended. */
let fate = UNCHANGED, isOver = false;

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
const hint = words => words ? p(words.startsWith("claudlobby ") ? el("code", words) : sentence(words)) : "";
/** How many there are, and of what. */
const count = keys => `${keys.length} ${keys.every(key => key.kind === "key") ? s(keys, "key", "keys") : s(keys, "value", "keys and values")}`;
const FOOT = () => p({class: "foot"}, icon("lock"),
  el("span", `This window comes from ${PC} itself. The key goes straight there. The website and the chat can’t see it.`));

/** Whom the keys are for: the team, or one bot of it alone. */
const whose = () => page.bot ? `${page.bot} alone, in ${page.team}` : page.team;

// --- what is asked ----------------------------------------------------------------------

const UNDER_WAY = new Set(["started", "checking", "saving", "restarting"]);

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
async function act(name, given = {}) {
  step = name;
  isWaiting = true;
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

/** End the window: here at once, and on the computer, which forgets what was typed. A save that has begun goes on. */
function leave() {
  if (isOver) return;
  if (token) post({step: "end"}, {keepalive: true}).catch(() => {});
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
    if (!told?.token) return show({state: "ended"});
    token = told.token;
    act("open");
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
  draw(title, ...words, go(button("Try again", () => act("open"), {class: "primary"}), notNow()), FOOT());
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
  const text = JSON.stringify(state);
  if (text === onPage) return;
  onPage = text;
  isWaiting = UNDER_WAY.has(state.state) || state.state === "offline";
  // What came of a save is known once the computer has said so. Until then, and when it can't say, it may be there.
  if (state.is_saved) fate = IS_SAVED;
  else if (fate !== IS_SAVED) fate = step === "save" && (isWaiting || state.state === "ended" || state.may_be_saved) ? PERHAPS : UNCHANGED;
  (VIEWS[state.state] ?? VIEWS.unopened)(state, "");
}

// --- the page comes and goes -------------------------------------------------------------------

addEventListener("pagehide", leave);
// One that the browser shows again from its memory has ended when it went away.
addEventListener("pageshow", event => event.persisted && over("This window has ended", AGAIN));
if (token) act("open");
else if (isHere) code("");
else over("This link no longer opens the window", "Each link works once, and only for a moment. No key was changed.", AGAIN);
}
