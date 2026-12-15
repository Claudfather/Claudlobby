// The website's admission contract for the connected view: the website publishes index.html, style.css and
// workspace.css only when they keep to the finite forms below, so a change outside them stops its build. These checks
// mirror that contract here so core CI catches it first. Change them only together with the website. Here a linked
// file need only be in this folder, where the website also needs it in its pinned list; and CSS is read with patterns,
// where the website parses it, so a stylesheet the parser cannot read is caught only there.
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFile, readdir } from 'node:fs/promises';

const ui = name => new URL(`../claudlobby/plane/ui/${name}`, import.meta.url);
const ENTRY = 'app.js';
const TAGS = new Set('html head meta title link body section header div p h1 h2 nav button span main input dialog textarea b pre script details summary label select option small'.split(' '));
const ATTRIBUTES = new Set('lang charset name content rel href class aria-label id data-view type hidden role aria-live title aria-pressed placeholder autocomplete aria-labelledby aria-modal src value disabled rows maxlength'.split(' '));
const VALUELESS = new Set(['hidden', 'disabled']);
const DISABLEABLE = new Set(['button', 'input', 'select', 'option']);
const FUNCTIONS = new Set(['calc', 'color-mix', 'linear-gradient', 'max', 'min', 'minmax', 'repeat', 'rgba', 'rotate', 'var']);
const AT_RULES = new Set(['media', 'keyframes']);

// Every problem in the document, each with the tag it was found in.
function documentProblems(html, files) {
  const problems = [];
  const fail = (tag, why) => problems.push(`${why}: ${tag}`);
  if (html.split('<!--CONNECTED_CONTEXT-->').length !== 2) fail('<!--CONNECTED_CONTEXT-->', 'needs exactly one context marker');
  if (!html.includes('</head>')) fail('</head>', 'needs a head');
  if (!html.includes(`<script type="module" src="/${ENTRY}"></script>`)) fail(ENTRY, 'needs the module entry script');
  let position = 0, scripts = 0;
  for (const token of html.matchAll(/<!--[\s\S]*?-->|<!DOCTYPE html>|<!doctype html>|<[^<>]*>/g)) {
    const tag = token[0];
    if (html.slice(position, token.index).includes('<')) fail(tag, 'stray < in text before');
    position = token.index + tag.length;
    if (tag.startsWith('<!--')) {
      if (tag.length < 7 || /[<>]|--/.test(tag.slice(4, -3))) fail(tag, 'comment form');
      continue;
    }
    if (/^<!doctype html>$/i.test(tag)) continue;
    const closing = /^<\/([a-z][a-z0-9-]*)\s*>$/.exec(tag);
    if (closing) { if (!TAGS.has(closing[1])) fail(tag, 'tag'); continue; }
    const opening = /^<([a-z][a-z0-9-]*)((?:\s+[a-z][a-z0-9-]*(?:="[^"<>]*")?)*)\s*\/?\s*>$/.exec(tag);
    if (!opening || !TAGS.has(opening[1])) { fail(tag, 'tag or attribute syntax'); continue; }
    const element = opening[1], attrs = new Map();
    if (element === 'script') scripts++;
    for (const [, attr, value] of opening[2].matchAll(/\s+([a-z][a-z0-9-]*)(?:="([^"<>]*)")?/g)) {
      if (!ATTRIBUTES.has(attr)) fail(tag, `attribute ${attr}`);
      else if (attrs.has(attr)) fail(tag, `repeated ${attr}`);
      else if (value === undefined && !VALUELESS.has(attr)) fail(tag, `${attr} without a value`);
      else if (attr === 'value' && element !== 'option') fail(tag, 'value off an option');
      else if (attr === 'disabled' && (value !== undefined || !DISABLEABLE.has(element))) fail(tag, 'disabled form');
      attrs.set(attr, value);
    }
    for (const attr of ['rows', 'maxlength']) {
      if (attrs.has(attr) && (element !== 'textarea' || !/^[1-9][0-9]{0,3}$/.test(attrs.get(attr) ?? ''))) fail(tag, `${attr} form`);
    }
    if (attrs.has('href') && element !== 'link' || attrs.has('src') && element !== 'script' ||
        element === 'link' && (attrs.get('rel') !== 'stylesheet' || !attrs.has('href')) ||
        element === 'script' && (attrs.size !== 2 || attrs.get('type') !== 'module' || attrs.get('src') !== `/${ENTRY}`)) fail(tag, 'resource');
    for (const attr of ['href', 'src']) {
      if (attrs.has(attr) && !files.includes(attrs.get(attr).replace(/^\.?\//, ''))) fail(tag, `${attr} outside the view's files`);
    }
  }
  if (html.slice(position).includes('<')) fail('(end)', 'stray < in text');
  const bodies = [...html.matchAll(/<script\b[^>]*>([\s\S]*?)<\/script>/g)];
  if (scripts !== 1 || bodies.length !== 1 || bodies[0][1].trim()) fail('<script>', 'one module script, with nothing inline');
  return problems;
}

test('index.html keeps to the website\'s admitted tags and attributes', async () => {
  assert.deepEqual(documentProblems(await readFile(ui('index.html'), 'utf8'), await readdir(ui(''))), []);
});

test('the admission check refuses what the website refuses', () => {
  const page = body => `<!doctype html><html><head><!--CONNECTED_CONTEXT--></head><body>${body}<script type="module" src="/${ENTRY}"></script></body></html>`;
  const files = [ENTRY, 'style.css'];
  assert.deepEqual(documentProblems(page('<nav><button class="pill" type="button">Rooms</button></nav>'), files), []);
  for (const body of ['<button data-tab="rooms">Rooms</button>', '<span aria-hidden="true">x</span>', '<ul></ul>',
    '<input value="x">', '<button disabled="disabled">x</button>', '<div disabled></div>', '<button title>x</button>', '<textarea rows="0"></textarea>',
    '<p rows="2"></p>', '<a href="/x">x</a>', '<script>1</script>', '<link rel="stylesheet" href="/other.css">']) {
    assert.notDeepEqual(documentProblems(page(body), files), [], body);
  }
});

// The website parses each stylesheet and admits only these functions in its values, @media and @keyframes, and no
// escapes or url(). Selectors (:not, :is, :has) are not values; the functions are read from the innermost blocks, as
// the view's stylesheets do not nest. A vendor prefix (-webkit-…) counts as its own function.
for (const name of ['style.css', 'workspace.css']) {
  test(`${name} uses only CSS the website admits`, async () => {
    const css = (await readFile(ui(name), 'utf8')).replace(/\/\*[\s\S]*?\*\//g, '');
    assert.ok(!css.includes('\\'), 'no escapes');
    const declarations = [...css.matchAll(/\{([^{}]*)\}/g)].map(m => m[1]).join(';');
    const used = new Set([...declarations.matchAll(/(?<![\w-])(-?[a-z][\w-]*)\(/gi)].map(m => m[1])); // as written: the website's names are case-sensitive
    assert.deepEqual([...used].filter(fn => !FUNCTIONS.has(fn)), [], 'functions'); // url( included
    const rules = new Set([...css.matchAll(/@(-?[a-z][\w-]*)/gi)].map(m => m[1]));
    assert.deepEqual([...rules].filter(rule => !AT_RULES.has(rule)), [], 'at-rules');
  });
}
