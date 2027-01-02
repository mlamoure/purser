import type { components } from "../api/schema";

export type AgentMode = components["schemas"]["Mode"];
export type Anchor = components["schemas"]["Anchor"];
export type Filters = Record<string, string | boolean | number | string[]>;

export type PickableElement = HTMLElement | SVGElement;

export type PickedItem = {
  anchor: Anchor;
  label: string;
  element?: PickableElement | null;
  /** A pick can show a due date before its immutable schedule slot is read. */
  resolve?: () => Promise<Anchor>;
  identity?: string;
  /** The starting questions' key when the anchor alone does not tell it:
   * a holding's lots beyond its count are `lot.over_count` (#1324). */
  questions?: string;
};

export function pickKey(item: PickedItem): string {
  return item.identity ?? JSON.stringify(item.anchor);
}

export type AgentCompose = {
  mode: AgentMode;
  items: PickedItem[];
};

export type StartConversation = (items: PickedItem[], mode?: AgentMode, text?: string, returnTo?: HTMLElement | null) => void;

export const MAX_ANCHORS = 20;
export const MAX_REQUEST_TEXT = 4000;

export type AgentSettings = {
  enabled: boolean;
  customName: string;
  icon: string | null;
  expireDays: number;
};

export type PageView = { route: string; title: string; filters: Filters };

export type SendRequest = {
  mode: AgentMode;
  text: string;
  anchors: Anchor[];
  view: Omit<PageView, "title">;
};

/** Starting questions per kind, each with its two modes (decision 331). */
export type StartingQuestions = Record<string, components["schemas"]["StartingQuestions"]>;

/** Where an anchor's starting questions are served: a chart by its chart,
 * the shares in no lot, an Allocation view, a Tax tab part and a sale with
 * no lot have their own, else the kind's. */
export function questionKey(anchor: Anchor): string {
  if (anchor.kind === "chart") return `chart.${anchor.chart}`;
  if (anchor.kind === "allocation") return `allocation.${anchor.view}`;
  if (anchor.kind === "tax_summary") return anchor.part ? `tax_summary.${anchor.part}` : "tax_summary";
  if (anchor.kind === "sale") return anchor.disposition_id ? "sale" : "sale.no_lot";
  if (anchor.kind === "lot" && !anchor.lot_id) return "lot.not_in_a_lot";
  return anchor.kind;
}

/** The starting questions for what was picked, in the mode: the `many`
 * set for more than one item; for one, its variant's, else its kind's. */
export function startingQuestions(all: StartingQuestions | undefined, compose: AgentCompose): string[] {
  const [first, ...more] = compose.items;
  if (!all || !first) return [];
  if (more.length) return all.many?.[compose.mode] ?? [];
  return (all[first.questions ?? questionKey(first.anchor)] ?? all[first.anchor.kind])?.[compose.mode] ?? [];
}
