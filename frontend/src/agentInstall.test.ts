import assert from "node:assert/strict";
import { test } from "node:test";
import { configSnippet, guessOs, installCommand, refNote } from "./agentInstall.ts";

const SRC = "git+https://github.com/example/ModelHarbor@v1.2.3#subdirectory=backend";

test("the command differs by OS and always names the source", () => {
  assert.equal(installCommand("linux", { uv_source: SRC }),
    `sudo -u <service-user> -H uv tool install "${SRC}"`);
  assert.equal(installCommand("macos", { uv_source: SRC }),
    `sudo -u <service-user> -H /opt/homebrew/bin/uv tool install "${SRC}"`);
  assert.equal(installCommand("windows", { uv_source: SRC }), `uv tool install "${SRC}"`);
});

test("the config snippet has this service's address and never a token", () => {
  const text = configSnippet({ service: "https://modelharbor.example.lan", https: true });
  assert.match(text, /^service: https:\/\/modelharbor\.example\.lan\nname: <agent name>\ntiers:/);
  assert.doesNotMatch(text, /token|allow_http/i);
});

test("a plain http address asks for allow_http, as the agent would", () => {
  const text = configSnippet({ service: "http://modelharbor.example.lan:8765", https: false }, "ai-01");
  assert.match(text, /allow_http: true/);
  assert.match(text, /name: ai-01/);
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
