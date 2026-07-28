// V8 only reports coverage for files the test process actually loaded, so a
// new console module that nobody imports would be invisible to the gate and
// pass at "100%".  This census imports every pure module, which forces its
// untested lines into the report, and keeps the DOM allowlist honest.

import assert from "node:assert/strict";
import { readFile, readdir } from "node:fs/promises";
import { describe, it } from "node:test";

const STATIC_URL = new URL("../../lab/observer/static/", import.meta.url);
const PACKAGE_URL = new URL("../../package.json", import.meta.url);
const STATIC_PREFIX = "lab/observer/static/";

// Modules that wire the DOM and cannot be imported outside a browser.  Adding
// one here is a deliberate decision: it removes the module from the coverage
// gate, so the test below requires a matching --test-coverage-exclude flag.
const DOM_MODULES = ["app.js"];

async function consoleModules() {
  return (await readdir(STATIC_URL)).filter((name) => name.endsWith(".js"));
}

describe("console module census", () => {
  it("imports every pure module so the coverage gate can measure it", async () => {
    const pure = (await consoleModules()).filter((name) => !DOM_MODULES.includes(name));
    assert.ok(pure.length > 0, "no pure console module was found");

    for (const name of pure) {
      let module;
      try {
        module = await import(new URL(name, STATIC_URL));
      } catch (error) {
        assert.fail(
          `${name} cannot be imported outside a browser (${error.message}). `
          + "Add it to DOM_MODULES here and to --test-coverage-exclude in package.json "
          + "if it wires the DOM; otherwise keep it importable so coverage can see it.",
        );
      }
      assert.ok(
        Object.keys(module).length > 0,
        `${name} exports nothing, so no test can cover it`,
      );
    }
  });

  it("keeps the DOM allowlist in step with the coverage configuration", async () => {
    const manifest = JSON.parse(await readFile(PACKAGE_URL, "utf8"));
    const script = manifest.scripts.test;

    // A narrowed include would silently shrink the measured set back down.
    assert.match(script, /--test-coverage-include=lab\/observer\/static\/\*\.js(\s|$)/);

    const excluded = [...script.matchAll(/--test-coverage-exclude=(\S+)/g)]
      .map((match) => match[1].replace(STATIC_PREFIX, ""));
    assert.deepEqual(excluded.toSorted(), DOM_MODULES.toSorted());

    const present = await consoleModules();
    for (const name of DOM_MODULES) {
      assert.ok(present.includes(name), `${name} is allowlisted but no longer exists`);
    }
  });
});
