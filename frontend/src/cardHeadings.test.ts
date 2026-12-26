// Run with `npm test` (Node's built-in runner).
import assert from "node:assert/strict";
import { test } from "node:test";
import { cardHeadings, type HtmlNode } from "./cardHeadings.ts";

const h = (level: number, properties = {}): HtmlNode => ({ type: "element", tagName: `h${level}`, properties, children: [] });
const flat = (n: HtmlNode): HtmlNode[] => [n, ...(n.children ?? []).flatMap(flat)];
function levels(...written: number[]): [string, unknown][] {
  const tree: HtmlNode = { type: "root", children: written.map((l) => h(l)) };
  cardHeadings()(tree);
  return tree.children!.map((n) => [n.tagName!, n.properties!.className]);
}
const tags = (...written: number[]) => levels(...written).map(([tag]) => tag).join(" ");

test("a card's headings start below the page's own and keep the look they had", () => {
  assert.deepEqual(levels(1, 2), [["h3", ["as-h1"]], ["h4", ["as-h2"]]]);
});

test("a level the card skipped is not skipped on the page", () => {
  assert.equal(tags(1, 3, 3, 2, 4), "h3 h4 h4 h4 h5");
  assert.equal(tags(2, 4, 1, 2), "h3 h4 h3 h4");
  assert.equal(tags(3, 1), "h3 h3");
});

test("deep headings stop at the last level", () => {
  assert.equal(tags(1, 2, 3, 4, 5, 6), "h3 h4 h5 h6 h6 h6");
});

test("headings inside other elements count in the card's order, and the rest stays", () => {
  const p: HtmlNode = { type: "element", tagName: "p", properties: {}, children: [{ type: "text" }] };
  const tree: HtmlNode = {
    type: "root",
    children: [h(1, { align: "center" }), { type: "element", tagName: "div", properties: {}, children: [h(2), p] }, h(1)],
  };
  cardHeadings()(tree);
  assert.deepEqual(flat(tree).map((n) => n.tagName), [undefined, "h3", "div", "h4", "p", undefined, "h3"]);
  assert.deepEqual(tree.children![0].properties, { align: "center", className: ["as-h1"] });
  assert.deepEqual(p.properties, {});
});
