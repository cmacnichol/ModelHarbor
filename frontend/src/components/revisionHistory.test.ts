import assert from "node:assert/strict";
import { test } from "node:test";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { createServer } from "vite";

test("Library shows complete commits, both turns of a rollback and unknown dates", async () => {
  const server = await createServer({
    configFile: false,
    server: { middlewareMode: true, hmr: false, watch: null },
    esbuild: { jsx: "automatic" },
    optimizeDeps: { noDiscovery: true },
  });
  try {
    const { RevisionRows } = await server.ssrLoadModule("/src/components/RevisionHistory.tsx");
    const a = "a".repeat(40);
    const b = "b".repeat(40);
    const rows = [
      { revision: a, became_current: "2026-12-17T14:05:02Z" },
      { revision: b, became_current: "2026-12-16T10:05:02Z" },
      { revision: a, became_current: null },
      { revision: null, became_current: null },
    ];
    const html = renderToStaticMarkup(createElement(RevisionRows, { rows }));
    assert.deepEqual(html.match(/[ab]{40}/g), [a, b, a]);
    assert.equal(html.match(/Current/g)?.length, 1);
    assert.ok(html.includes(new Date(rows[0].became_current!).toLocaleString()));
    assert.match(html, /Date unknown/);
    assert.match(html, /Commit unknown/);
  } finally {
    await server.close();
  }
});
