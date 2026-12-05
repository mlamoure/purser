import { useId, useState } from "react";
import { Button, Input } from "../../components/ui";
import { Segmented } from "../../components/Segmented";
import { groupCategories } from "../../components/CategorySelect";
import { formatMoney, moneySign } from "../../lib/money";
import { cn } from "../../lib/utils";
import {
  BALANCE_ONLY,
  NO_CATEGORY,
  OWN_PATH,
  categoryChoice,
  categoryGroup,
  chooseCategory,
  selectClass,
  type AccountOut,
  type CategoryGroup,
  type FileCategory,
  type Request,
} from "./model";
import { Footer, GroupRow, n, pathLabel } from "./parts";

const SHOW_FIRST = 8;

const GROUPS: { key: CategoryGroup; title: string }[] = [
  { key: "unplaced", title: "Can't be placed" },
  { key: "new", title: "Will be created" },
  { key: "matched", title: "Goes to a category you have" },
];

/** Step 3: every file category with its lines, total and where it goes.
 * Categories whose names cannot become a category come first and hold
 * Next: the commit would refuse the import on them. */
export function CategoriesStep({
  categories,
  request,
  existing,
  quicken,
  busy,
  waiting = false,
  onChange,
  onBack,
  onNext,
  nextLabel,
}: {
  categories: FileCategory[];
  request: Request;
  existing: AccountOut[];
  quicken: boolean;
  busy: boolean;
  /** The change's preview is on its way or was refused: Next waits. */
  waiting?: boolean;
  onChange: (next: Request) => void;
  onBack: () => void;
  onNext: () => void;
  nextLabel: string;
}) {
  const [filter, setFilter] = useState("");
  const [view, setView] = useState<"needs" | "new" | "all">("all");
  const [expanded, setExpanded] = useState<Set<CategoryGroup>>(new Set());
  const filterId = useId();
  const known = new Set(existing.map((c) => c.path));
  const names = new Map(existing.map((c) => [c.path, c.name]));
  const groups = groupCategories(existing);

  const grouped = new Map<CategoryGroup, FileCategory[]>();
  for (const c of categories) {
    const g = categoryGroup(c, request, known);
    grouped.set(g, [...(grouped.get(g) ?? []), c]);
  }
  const count = (g: CategoryGroup) => grouped.get(g)?.length ?? 0;
  const unplaced = count("unplaced");
  const q = filter.trim().toLowerCase();

  function goesTo(c: FileCategory) {
    const choice = categoryChoice(c, request);
    const own = c.resolves_to[0]?.path;
    const ownLabel = c.error
      ? "Choose where these go…"
      : own
        ? `${c.resolves_to.every((t) => t.exists) ? "" : "New: "}${pathLabel(own, names)}`
        : "Its own name";
    const mapped = choice !== OWN_PATH && choice !== NO_CATEGORY && choice !== BALANCE_ONLY ? choice : null;
    return (
      <>
        <select
          aria-label={`Where ${c.name} goes`}
          aria-invalid={c.error && choice === OWN_PATH ? true : undefined}
          className={cn(selectClass, c.error && choice === OWN_PATH && "border-destructive")}
          value={choice}
          disabled={busy}
          onChange={(e) => onChange(chooseCategory(request, c.name, e.target.value))}
        >
          <option value={OWN_PATH}>{ownLabel}</option>
          {mapped && !known.has(mapped) && <option value={mapped}>New: {pathLabel(mapped, names)}</option>}
          {groups.map((g) => (
            <optgroup key={g.label} label={g.label}>
              {g.options.map((o) => (
                <option key={o.path} value={o.path}>
                  {o.name}
                </option>
              ))}
            </optgroup>
          ))}
          <option value={NO_CATEGORY}>No category</option>
          <option value={BALANCE_ONLY}>Balance adjustment, not spending or income</option>
        </select>
        {c.error && choice === OWN_PATH && (
          <div className="mt-0.5 text-xs text-destructive">
            This name can't become a category. The import would stop here.
          </div>
        )}
        {mapped && c.existing_category?.path === mapped && (
          <div className="mt-0.5 text-xs text-muted-foreground">Same name</div>
        )}
        {choice === OWN_PATH && c.resolves_to.length > 1 && (
          <div className="mt-0.5 text-xs text-muted-foreground">
            {c.resolves_to.map((t) => `${moneySign(t.total) > 0 ? "Money in" : "Money out"} goes to ${pathLabel(t.path, names)}`).join("; ")}
          </div>
        )}
      </>
    );
  }

  const show = (g: CategoryGroup) =>
    view === "all" || (view === "needs" && g === "unplaced") || (view === "new" && g === "new");

  return (
    <div>
      <h2 data-step-heading tabIndex={-1} className="mb-1 text-base font-semibold focus:outline-none">Categories</h2>
      <p className="mb-3 text-sm text-muted-foreground">
        {n(categories.length)} {categories.length === 1 ? "category" : "categories"} in the file: {n(count("matched"))} go to a category you have,{" "}
        {n(count("new"))} will be created
        {unplaced ? `, ${n(unplaced)} can't be placed until you say where` : ""}. You can rename new
        categories later in Settings › Categories.
      </p>
      <div className="mb-2 flex flex-wrap items-center gap-3">
        <label htmlFor={filterId} className="sr-only">
          Filter categories
        </label>
        <Input
          id={filterId}
          placeholder="Filter categories"
          className="h-8 w-64 text-sm"
          value={filter}
          onChange={(e) => setFilter(e.target.value)}
        />
        <Segmented
          label="Show"
          value={view}
          onChange={setView}
          options={[
            { value: "needs", label: `Needs you (${unplaced})` },
            { value: "new", label: "New" },
            { value: "all", label: "All" },
          ]}
        />
      </div>
      <div className="overflow-x-auto">
        <table className="w-full text-sm">
          <thead>
            <tr>
              <th className="w-[30%] border-b border-border px-3 py-2 text-left font-medium text-muted-foreground">
                {quicken ? "Quicken category" : "File category"}
              </th>
              <th className="border-b border-border px-3 py-2 text-right font-medium text-muted-foreground">Lines</th>
              <th className="border-b border-border px-3 py-2 text-right font-medium text-muted-foreground">Total</th>
              <th className="w-[40%] border-b border-border px-3 py-2 text-left font-medium text-muted-foreground">
                Goes to
              </th>
            </tr>
          </thead>
          <tbody>
            {GROUPS.filter((g) => show(g.key)).map((g) => {
              const all = grouped.get(g.key) ?? [];
              const list = all.filter(
                (c) =>
                  !q ||
                  c.name.toLowerCase().includes(q) ||
                  (c.resolves_to[0]?.path ?? "").toLowerCase().includes(q),
              );
              if (!list.length) return null;
              const limit = g.key === "unplaced" || q || expanded.has(g.key) || view !== "all" ? list.length : SHOW_FIRST;
              return [
                <GroupRow key={`${g.key}-h`} colSpan={4} label={g.title} count={all.length} attention={g.key === "unplaced"} />,
                ...list.slice(0, limit).map((c) => (
                  <tr
                    key={c.name}
                    className={g.key === "unplaced" ? "[&>td:first-child]:shadow-[inset_3px_0_0_var(--color-destructive)]" : undefined}
                  >
                    <td className={cn("border-b border-border px-3 py-2 align-top", c.error && "font-mono text-[13px]")}>
                      <span className={c.error ? "font-semibold" : "font-medium"}>{c.name}</span>
                    </td>
                    <td className="border-b border-border px-3 py-2 text-right align-top tabular-nums">{n(c.entries)}</td>
                    <td
                      className={cn(
                        "border-b border-border px-3 py-2 text-right align-top tabular-nums",
                        moneySign(c.total) > 0 && "text-success",
                      )}
                    >
                      {formatMoney(c.total)}
                    </td>
                    <td className="border-b border-border px-3 py-2 align-top">{goesTo(c)}</td>
                  </tr>
                )),
                list.length > limit ? (
                  <tr key={`${g.key}-more`}>
                    <td colSpan={4} className="border-b border-border px-3 py-2 text-sm text-muted-foreground">
                      <button
                        type="button"
                        className="text-primary hover:underline"
                        onClick={() => setExpanded(new Set([...expanded, g.key]))}
                      >
                        Show {n(list.length - limit)} more
                      </button>{" "}
                      · or filter
                    </td>
                  </tr>
                ) : null,
              ];
            })}
          </tbody>
        </table>
      </div>
      <Footer>
        <Button variant="outline" onClick={onBack}>
          Back
        </Button>
        <Button onClick={onNext} disabled={busy || waiting || unplaced > 0}>
          {nextLabel}
        </Button>
        {unplaced > 0 && (
          <span className="text-xs text-warning">
            Place the {n(unplaced)} {unplaced === 1 ? "category" : "categories"} marked in red to go on.
          </span>
        )}
      </Footer>
    </div>
  );
}
