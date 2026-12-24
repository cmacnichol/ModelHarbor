import assert from "node:assert/strict";
import { test } from "node:test";
import { guessOs, installCommand, refNote } from "./agentInstall.ts";

const SRC = "git+https://github.com/example/ModelHarbor@v1.2.3#subdirectory=backend";

test("the command differs by OS and always names the source", () => {
  assert.equal(installCommand("linux", { uv_source: SRC }),
    `sudo -u <service-user> -H uv tool install "${SRC}"`);
  assert.equal(installCommand("macos", { uv_source: SRC }),
    `sudo -u <service-user> -H /opt/homebrew/bin/uv tool install "${SRC}"`);
  assert.equal(installCommand("windows", { uv_source: SRC }), `uv tool install "${SRC}"`);
});

test("the note says whether the links are for the release or the default branch", () => {
  assert.match(refNote({ version: "1.2.3", ref: "v1.2.3", ref_is_tag: true }), /release v1\.2\.3/);
  const branch = refNote({ version: "1.2.3", ref: "main", ref_is_tag: false });
  assert.match(branch, /no release tag/);
  assert.match(branch, /default branch \(main\)/);
});

test("the browser's platform picks the OS to open first", () => {
  assert.equal(guessOs("MacIntel"), "macos");
  assert.equal(guessOs("Win32"), "windows");
  assert.equal(guessOs("Linux x86_64"), "linux");
  assert.equal(guessOs("PlayStation"), null);
});
