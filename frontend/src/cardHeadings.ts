// A model card writes its headings as a page of its own, from h1 on and often with levels left out.
// On the model page they stand under "Model card" (an h2), so they start at h3 and skip no level
// (issue 341). The class keeps the look of the level the card wrote. Pure, so it is unit-tested.
const UNDER = 2; // the level of "Model card"

export interface HtmlNode {
  type: string;
  tagName?: string;
  properties?: Record<string, unknown>;
  children?: HtmlNode[];
}

/** A rehype plugin; it runs after the sanitizer, which would drop the class. */
export function cardHeadings() {
  return (tree: HtmlNode) => {
    const above: number[] = []; // the headings the current one stands under, as the card wrote them
    const visit = (node: HtmlNode) => {
      const written = Number(/^h([1-6])$/.exec(node.tagName ?? "")?.[1] ?? 0);
      if (written) {
        while (above.length > 0 && above[above.length - 1] >= written) above.pop();
        above.push(written);
        node.tagName = `h${Math.min(UNDER + above.length, 6)}`;
        node.properties = { ...node.properties, className: [`as-h${written}`] };
      }
      node.children?.forEach(visit);
    };
    visit(tree);
  };
}
