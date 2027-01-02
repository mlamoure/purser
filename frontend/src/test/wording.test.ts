import ts from "typescript";
import { describe, expect, it } from "vitest";

/* One word for one thing (#1632, decision 474): "match" when something
 * recorded in Purser meets its bank transaction, and "bank transaction" for
 * what the bank sent. The stored names (`merges`, `merge_id`, `/merges`) stay
 * in code; nobody reads them on a page. */

const sources = {
  ...import.meta.glob<string>("../**/*.{ts,tsx}", { query: "?raw", import: "default", eager: true }),
  ...import.meta.glob<string>("../../widgets/**/*.{ts,tsx}", { query: "?raw", import: "default", eager: true }),
};

/** The words a file can put on screen: its strings, template text and JSX
 * text, never its comments, imports or identifiers. */
function visible(path: string, text: string): string[] {
  const file = ts.createSourceFile(path, text, ts.ScriptTarget.Latest, false, ts.ScriptKind.TSX);
  const found: string[] = [];
  const visit = (node: ts.Node) => {
    if (ts.isImportDeclaration(node)) return;
    if (
      ts.isJsxText(node) ||
      ts.isStringLiteralLike(node) ||
      ts.isTemplateHead(node) ||
      ts.isTemplateMiddleOrTemplateTail(node)
    )
      found.push(node.text.replace(/\s+/g, " ").trim());
    ts.forEachChild(node, visit);
  };
  visit(file);
  return found;
}

const BANK_ROW = /\b(?:bank(?:['’]s|&apos;s)?|feed)(?: own)? rows?\b/i;
const MERGE = /\b(?:un)?merg(?:e|es|ed|ing)\b/i;
/** An API path ("/merges/{merge_id}") or a query key ("merges"). */
const NAME = /^\/merges\b|^merges$/;
/** One tag merges into another (#1728): the word's only meaning on a page. */
const TAGS_PAGE = /\/pages\/settings\/Tags\.tsx$/;

describe("The words of the apps (#1632)", () => {
  it('never says "bank row" or "merge" where a person reads it', () => {
    const offenders = Object.entries(sources)
      .filter(([path]) => !/\.test\.tsx?$|schema\.d\.ts$|^\.\/|\/test\//.test(path))
      .flatMap(([path, text]) =>
        visible(path, text)
          .filter((words) => BANK_ROW.test(words) || (MERGE.test(words) && !NAME.test(words) && !TAGS_PAGE.test(path)))
          .map((words) => `${path}: ${words}`),
      );
    expect(Object.keys(sources).length).toBeGreaterThan(50);
    expect(offenders).toEqual([]);
  });

  it("reads a page's words, not its code", () => {
    expect(visible("x.tsx", 'const merge = <b title="Unmerge">Merge {n} // bank row</b>; // bank row')).toEqual([
      "Unmerge",
      "Merge",
      "// bank row",
    ]);
  });
});
