/* Reading the labelled fields of components/AccountFields (#1489). */

/** The labelled fields in `within` (the page by default): each label with its
 * value's text, in the order they show. */
export function fields(within: ParentNode = document.body): Record<string, string> {
  return Object.fromEntries(
    [...within.querySelectorAll("dt")].map((dt) => [dt.textContent ?? "", dt.nextElementSibling?.textContent ?? ""]),
  );
}
