import { test } from "node:test";
import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";

// The connected release admits only these CSS functions in the view's declarations; anything else stops its build.
// Selectors (:not, :has, :is) and at-rule conditions sit outside the innermost blocks. Nested rules are not read here:
// the view's stylesheets do not nest. A vendor prefix (-webkit-…) counts as its own function.
const ADMITTED = new Set(["calc", "color-mix", "linear-gradient", "max", "min", "minmax", "repeat", "rgba", "rotate", "var"]);

for (const name of ["style.css", "workspace.css"]) {
  test(`${name} uses only CSS functions the connected release admits`, async () => {
    const css = (await readFile(new URL(`../claudlobby/plane/ui/${name}`, import.meta.url), "utf8")).replace(/\/\*[\s\S]*?\*\//g, "");
    const declarations = [...css.matchAll(/\{([^{}]*)\}/g)].map(m => m[1]).join(";"); // innermost blocks only
    const used = new Set([...declarations.matchAll(/(?<![\w-])(-?[a-z][\w-]*)\(/gi)].map(m => m[1].toLowerCase()));
    assert.deepEqual([...used].filter(fn => !ADMITTED.has(fn)), []);
  });
}
