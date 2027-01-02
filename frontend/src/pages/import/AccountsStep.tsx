import { useId, useState, type ReactNode } from "react";
import { Badge, Button, Input } from "../../components/ui";
import { Segmented } from "../../components/Segmented";
import { accountTypeLabel } from "../../lib/labels";
import { formatDate } from "../../lib/dates";
import { formatMoney, negateMoney, sumMoney } from "../../lib/money";
import {
  ALL_TYPES,
  DEFAULT_ACCOUNT,
  accountGroup,
  accountNeed,
  isCreate,
  registerAccounts,
  selectClass,
  sendTo,
  startingRequest,
  unresolved,
  type AccountGroup,
  type AccountOut,
  type Preview,
  type Request,
  type Target,
} from "./model";
import { Footer, GroupRow, n } from "./parts";

const SHOW_FIRST = 6;
const CREATE = "__create__";
const SKIP = "__skip__";

const GROUPS: { key: AccountGroup; title: string }[] = [
  { key: "needs", title: "Needs you" },
  { key: "create", title: "Will be created" },
  { key: "matched", title: "Matches an account you have" },
  { key: "out", title: "Left out" },
];

type Row = Preview["accounts"][number];

const NAMED = "__named__";

/** Whether "Create new" at the suggested path can be offered: the server
 * makes that path from the name, and it is free (not a closed or other
 * account's own path). Otherwise the person names the new account. */
const createsAtSuggested = (row: Row) =>
  row.name !== DEFAULT_ACCOUNT &&
  row.suggested_type !== null &&
  !!row.suggested_path &&
  row.existing_account?.match !== "path";

/** The select's value for a target. */
function valueOf(target: Target | undefined, row: Row, naming: boolean): string {
  if (naming) return NAMED;
  if (target === undefined) return "";
  if (target === null) return SKIP;
  if (isCreate(target)) {
    // A name the person typed shows as that name, whatever the type.
    const ownName = (target.create.name ?? row.name) === row.name;
    if (row.suggested_type === null && row.name !== DEFAULT_ACCOUNT && !target.create.path && ownName)
      return `${CREATE}:${target.create.type ?? ""}`;
    return createsAtSuggested(row) && ownName ? CREATE : NAMED;
  }
  return target;
}

/** The new account "Create new" makes: the suggested one. */
function createFor(row: Row, type?: string): Target {
  return {
    create: {
      name: row.name,
      type: type ?? row.suggested_type ?? row.type,
      ...(row.suggested_path && !type ? { path: row.suggested_path } : {}),
    },
  };
}

/** Step 2: where each file account goes. Every account is pre-filled from
 * the suggested request; "Needs you" lists only what it could not settle. */
export function AccountsStep({
  preview,
  current,
  request,
  accounts,
  quicken,
  busy,
  waiting = false,
  onChange,
  onBack,
  onNext,
  nextLabel,
}: {
  preview: Preview;
  /** The latest preview of the request (its cutoff numbers), when there is one. */
  current: Preview | null;
  request: Request;
  accounts: AccountOut[];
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
  const [view, setView] = useState<"needs" | "all">("all");
  const [showClosed, setShowClosed] = useState(true);
  const [expanded, setExpanded] = useState<Set<AccountGroup>>(new Set());
  // Rows whose new account the person is naming (a file that names no
  // account, a name no path can be made from, a path another account has).
  const [naming, setNaming] = useState<Record<string, { name: string; type: string }>>({});
  const filterId = useId();
  const rows = registerAccounts(preview);
  const latest = new Map((current?.accounts ?? []).map((a) => [a.name, a]));
  const suggested = startingRequest(preview).account_map;
  const real = accounts.filter((a) => !a.is_virtual);

  const setTarget = (name: string, target: Target | undefined) => onChange(sendTo(request, name, target, quicken));
  const accountOf = (ref: Target | undefined) =>
    typeof ref === "string" ? real.find((a) => a.path === ref || a.id === ref) : undefined;
  const setOption = (name: string, change: Record<string, unknown>) =>
    onChange({
      ...request,
      account_options: {
        ...request.account_options,
        [name]: { ...(request.account_options[name] ?? {}), ...change },
      },
    });

  const q = filter.trim().toLowerCase();
  const visible = (row: Row) =>
    (!q || row.name.toLowerCase().includes(q)) && (showClosed || !row.closed);
  const grouped = new Map<AccountGroup, Row[]>();
  for (const row of rows) {
    const g = accountGroup(row, request.account_map[row.name], suggested);
    grouped.set(g, [...(grouped.get(g) ?? []), row]);
  }
  const needs = grouped.get("needs")?.length ?? 0;
  const closedCount = rows.filter((r) => r.closed && r.transactions > 0).length;
  const unplaced = rows.filter((r) => unresolved(r, request.account_map[r.name]));

  const summary = [
    `${n(rows.length)} account${rows.length === 1 ? "" : "s"}`,
    needs ? `${n(needs)} need${needs === 1 ? "s" : ""} you` : null,
    grouped.get("create")?.length ? `${n(grouped.get("create")!.length)} will be created` : null,
    grouped.get("matched")?.length
      ? `${n(grouped.get("matched")!.length)} match an account you have`
      : null,
    grouped.get("out")?.length ? `${n(grouped.get("out")!.length)} left out` : null,
  ]
    .filter(Boolean)
    .join(", ");

  function select(row: Row) {
    const target = request.account_map[row.name];
    const label = `Into Purser account for ${row.name === DEFAULT_ACCOUNT ? "the file" : row.name}`;
    const draft = naming[row.name];
    // A closed account takes no new rows: offered only when it is already
    // the target (a re-import, which writes nothing to it).
    const offered = real.filter((a) => !a.closed_at || a.path === target || a.id === target);
    const fileType = row.suggested_type ?? row.type;
    const value = valueOf(target, row, !!draft);
    return (
      <>
        <select
          aria-label={label}
          className={selectClass}
          value={value}
          disabled={busy}
          onChange={(e) => {
            const v = e.target.value;
            if (v !== NAMED && draft) {
              const rest = { ...naming };
              delete rest[row.name];
              setNaming(rest);
            }
            if (v === SKIP) setTarget(row.name, null);
            else if (v === CREATE) setTarget(row.name, createFor(row));
            else if (v === NAMED) {
              setNaming({ ...naming, [row.name]: { name: "", type: fileType } });
              setTarget(row.name, undefined);
            } else if (v.startsWith(`${CREATE}:`)) setTarget(row.name, createFor(row, v.slice(CREATE.length + 1)));
            else if (v) setTarget(row.name, v);
          }}
        >
          {value === "" && <option value="">Choose an account…</option>}
          {row.suggested_type === null && row.name !== DEFAULT_ACCOUNT && !row.existing_account
            ? ALL_TYPES.map((t) => (
                <option key={t} value={`${CREATE}:${t}`}>
                  Create new: {row.name} ({accountTypeLabel(t)})
                </option>
              ))
            : createsAtSuggested(row) && (
                <option value={CREATE}>
                  Create new: {row.name} ({accountTypeLabel(fileType)})
                </option>
              )}
          <option value={NAMED}>Create new account with a name…</option>
          <optgroup label="Your accounts">
            {offered.map((a) => (
              <option key={a.id} value={a.path}>
                {a.name}
                {a.closed_at ? " (closed)" : ""}
              </option>
            ))}
          </optgroup>
          <option value={SKIP}>Leave out</option>
        </select>
        {value === NAMED && (
          <NameNew
            label={row.name === DEFAULT_ACCOUNT ? "the file's rows" : row.name}
            value={draft ?? (isCreate(target) ? { name: target.create.name ?? "", type: target.create.type ?? fileType } : { name: "", type: fileType })}
            disabled={busy}
            onChange={(name, type) => {
              setNaming({ ...naming, [row.name]: { name, type } });
              if (name.trim()) setTarget(row.name, { create: { name: name.trim(), type } });
              else setTarget(row.name, undefined);
            }}
          />
        )}
      </>
    );
  }

  function subLine(row: Row) {
    const target = request.account_map[row.name];
    const need = accountNeed(row, suggested);
    const account = accountOf(target);
    const out: ReactNode[] = [];
    if (need && need !== "cutoff") out.push(<div key="need" className="mt-0.5 text-xs text-warning">{need}</div>);
    const found = latest.get(row.name)?.found_created;
    const willCreate = latest.get(row.name)?.will_create;
    if (isCreate(target) && found) {
      out.push(
        <div key="found" className="mt-0.5 text-xs text-muted-foreground">
          Goes into <span className="font-mono">{found}</span>, which an earlier import made: nothing new is created
        </div>,
      );
    } else if (isCreate(target)) {
      const path = willCreate?.path ?? target.create.path ?? (createsAtSuggested(row) ? row.suggested_path : null);
      out.push(
        <div key="new" className="mt-0.5 text-xs text-muted-foreground">
          New{path ? <> at <span className="font-mono">{path}</span></> : null}
        </div>,
      );
    } else if (account) {
      out.push(
        <div key="match" className="mt-0.5 flex items-center gap-1.5 text-xs text-muted-foreground">
          {row.existing_account?.path === account.path ? "Same name" : "Chosen"}
          {account.feed_provider && (
            <Badge variant="green" className="px-1.5 py-0">
              Bank feed
            </Badge>
          )}
        </div>,
      );
    } else if (target === null) {
      out.push(
        <div key="out" className="mt-0.5 text-xs text-muted-foreground">
          {row.transfers_only
            ? "Its transfers import as one-sided rows"
            : row.transactions === 0
              ? "No transactions in the file"
              : "Its rows are not imported; transfers into it import one-sided"}
        </div>,
      );
    }
    return out;
  }

  function options(row: Row) {
    const target = request.account_map[row.name];
    if (target === null || target === undefined) return null;
    const said = request.account_options[row.name];
    // A target just picked: what the server suggests for it is on its way,
    // and the last preview's signs are the old target's (#1700).
    if (!quicken && waiting && !said) return null;
    const option = said ?? {};
    const now = latest.get(row.name) ?? row;
    const account = accountOf(target) ?? accountOf(now.found_created);
    // Until Review recounts a Quicken remap, the choices describe the old feed.
    const check = now.mapped?.path === target || now.mapped?.id === target ? now.cutoff_check : null;
    const parts: ReactNode[] = [];
    if (check && typeof target === "string") {
      const differs = check.file_balance !== check.ledger_balance;
      parts.push(
        <fieldset key="cutoff" className="mt-2 grid gap-1.5 text-sm">
          <legend className="text-xs text-muted-foreground">
            Your bank feed starts {formatDate(check.first_feed_date)}.
            {differs &&
              ` With that cutoff, the file and Purser differ by ${formatMoney(
                sumMoney([check.file_balance, negateMoney(check.ledger_balance)]),
                { signDisplay: "never" },
              )} that day.`}
          </legend>
          {check.choices.map((c) => (
            <label key={c.cutoff} className="flex items-start gap-2">
              <input
                type="radio"
                name={`cutoff-${row.name}`}
                className="mt-1"
                checked={(option.cutoff ?? null) === c.cutoff}
                onChange={() => setOption(row.name, { cutoff: c.cutoff })}
              />
              <span>
                Import the file until {formatDate(c.cutoff)}{" "}
                <span className="text-muted-foreground">
                  ({c.suggested ? "suggested; " : ""}
                  {c.left_out.rows ? `${n(c.left_out.rows)} rows booked by neither` : "nothing left out"}
                  {c.overlap.rows ? `; ${n(c.overlap.rows)} rows overlap the feed` : ""})
                </span>
              </span>
            </label>
          ))}
        </fieldset>,
      );
    } else if (quicken ? option.cutoff : "cutoff" in option || account?.feed_provider) {
      parts.push(
        <label key="cutoff" className="mt-2 flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
          Rows from
          <Input
            type="date"
            aria-label={`Feed cutoff for ${row.name === DEFAULT_ACCOUNT ? "the file" : row.name}`}
            className="h-7 w-40 text-xs"
            value={option.cutoff ?? ""}
            onChange={(e) => setOption(row.name, { cutoff: e.target.value || null })}
          />
          on are left to your bank feed.
        </label>,
      );
    }
    if (!quicken && (now.sign.suspect || "invert" in option)) {
      const type = (isCreate(target) ? target.create.type : account?.type) ?? row.type;
      parts.push(
        <label key="invert" className="mt-2 flex items-center gap-2 text-xs">
          <input
            type="checkbox"
            checked={option.invert ?? false}
            onChange={(e) => setOption(row.name, { invert: e.target.checked })}
          />
          Amounts look reversed for a {accountTypeLabel(type).toLowerCase()}: flip their signs
        </label>,
      );
    }
    return parts;
  }

  const span = (row: Row) =>
    row.first_date ? `${row.first_date.slice(0, 4)} to ${row.closed ? row.last_date?.slice(0, 4) : formatShortMonth(row.last_date)}` : "—";

  return (
    <div>
      <h2 data-step-heading tabIndex={-1} className="mb-1 text-base font-semibold focus:outline-none">Accounts</h2>
      <p className="mb-3 text-sm text-muted-foreground">
        {summary}.{quicken && preview.accounts.some((a) => a.investment) ? " Investment accounts are in the Investments step." : ""}
      </p>
      <div className="mb-2 flex flex-wrap items-center gap-3">
        <label htmlFor={filterId} className="sr-only">
          Filter accounts
        </label>
        <Input
          id={filterId}
          placeholder="Filter accounts"
          className="h-8 w-64 text-sm"
          value={filter}
          onChange={(e) => setFilter(e.target.value)}
        />
        <Segmented
          label="Show"
          value={view}
          onChange={setView}
          options={[
            { value: "needs", label: `Needs you (${needs})` },
            { value: "all", label: "All" },
          ]}
        />
        {quicken && closedCount > 0 && (
          <label className="flex items-center gap-1.5 text-sm">
            <input type="checkbox" checked={showClosed} onChange={(e) => setShowClosed(e.target.checked)} />
            Show closed accounts
          </label>
        )}
      </div>
      <div className="overflow-x-auto">
        <table className="w-full text-sm">
          <thead>
            <tr>
              <th className="w-[30%] border-b border-border px-3 py-2 text-left font-medium text-muted-foreground">
                {quicken ? "Quicken account" : "File account"}
              </th>
              <th className="w-[38%] border-b border-border px-3 py-2 text-left font-medium text-muted-foreground">
                Into Purser account
              </th>
              {quicken && (
                <th className="border-b border-border px-3 py-2 text-left font-medium text-muted-foreground">History</th>
              )}
              <th className="border-b border-border px-3 py-2 text-right font-medium text-muted-foreground">Rows</th>
            </tr>
          </thead>
          <tbody>
            {GROUPS.filter((g) => view === "all" || g.key === "needs").map((g) => {
              const all = grouped.get(g.key) ?? [];
              const list = all.filter(visible);
              if (!list.length) return null;
              const limit = g.key === "needs" || q || expanded.has(g.key) ? list.length : SHOW_FIRST;
              const cols = quicken ? 4 : 3;
              return [
                <GroupRow key={`${g.key}-h`} colSpan={cols} label={g.title} count={all.length} attention={g.key === "needs"} />,
                ...list.slice(0, limit).map((row) => (
                  <tr key={row.name} className={g.key === "needs" ? "[&>td:first-child]:shadow-[inset_3px_0_0_var(--color-warning)]" : undefined}>
                    <td className="border-b border-border px-3 py-2 align-top">
                      <div className="font-semibold">{row.name === DEFAULT_ACCOUNT ? "The file's rows" : row.name}</div>
                      <div className="mt-0.5 text-xs text-muted-foreground">
                        {row.transfers_only
                          ? "Named only in transfers"
                          : quicken
                            ? row.quicken_type
                            : accountTypeLabel(row.type)}
                        {row.closed ? ` · closed ${row.closed_on?.slice(0, 4) ?? ""}` : ""}
                      </div>
                    </td>
                    <td className="border-b border-border px-3 py-2 align-top">
                      {select(row)}
                      {subLine(row)}
                      {options(row)}
                    </td>
                    {quicken && <td className="border-b border-border px-3 py-2 align-top text-sm">{span(row)}</td>}
                    <td className="border-b border-border px-3 py-2 text-right align-top tabular-nums">{n(row.transactions)}</td>
                  </tr>
                )),
                list.length > limit ? (
                  <tr key={`${g.key}-more`}>
                    <td colSpan={cols} className="border-b border-border px-3 py-2 text-sm text-muted-foreground">
                      <button
                        type="button"
                        className="text-primary hover:underline"
                        onClick={() => setExpanded(new Set([...expanded, g.key]))}
                      >
                        Show {n(list.length - limit)} more
                      </button>{" "}
                      · defaults are filled in; open only to change one
                    </td>
                  </tr>
                ) : null,
              ];
            })}
          </tbody>
        </table>
      </div>
      {quicken && closedCount > 0 && (
        <label className="mt-4 flex items-start gap-2 text-sm">
          <input
            type="checkbox"
            className="mt-1"
            checked={request.close_closed ?? false}
            onChange={(e) => onChange({ ...request, close_closed: e.target.checked })}
          />
          <span>
            Close the accounts Quicken marks closed, on Quicken's closing date, once they hold nothing{" "}
            <span className="text-muted-foreground">
              ({n(closedCount)} account{closedCount === 1 ? "" : "s"}; one with money left in it stays open and
              is listed after the import)
            </span>
          </span>
        </label>
      )}
      <Footer>
        <Button variant="outline" onClick={onBack}>
          Back
        </Button>
        <Button onClick={onNext} disabled={busy || waiting || unplaced.length > 0}>
          {nextLabel}
        </Button>
        {unplaced.length > 0 ? (
          <span className="text-xs text-warning">
            Choose where {unplaced.length === 1 ? "the account" : `the ${unplaced.length} accounts`} under Needs you{" "}
            {unplaced.length === 1 ? "goes" : "go"} to go on.
          </span>
        ) : (
          <span className="text-xs text-muted-foreground">Nothing is imported until the last step.</span>
        )}
      </Footer>
    </div>
  );
}

/** "Nov 2026" for a date. */
function formatShortMonth(day: string | null | undefined): string {
  if (!day) return "";
  const [y, m] = day.split("-");
  return `${["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"][Number(m) - 1]} ${y}`;
}

/** The name and type of a new account the person names: the one place the
 * page asks for them (a file that names no account, a name no path can be
 * made from, a path another account already has). The path is made from
 * the name. */
function NameNew({
  label,
  value,
  disabled,
  onChange,
}: {
  label: string;
  value: { name: string; type: string };
  disabled: boolean;
  onChange: (name: string, type: string) => void;
}) {
  return (
    <div className="mt-2 flex flex-wrap items-center gap-2">
      <Input
        aria-label={`Name of the new account for ${label}`}
        placeholder="Account name"
        className="h-8 w-48 text-sm"
        value={value.name}
        disabled={disabled}
        onChange={(e) => onChange(e.target.value, value.type)}
      />
      <select
        aria-label={`Type of the new account for ${label}`}
        className={`${selectClass} w-auto`}
        value={value.type}
        disabled={disabled}
        onChange={(e) => onChange(value.name, e.target.value)}
      >
        {ALL_TYPES.map((t) => (
          <option key={t} value={t}>
            {accountTypeLabel(t)}
          </option>
        ))}
      </select>
    </div>
  );
}
