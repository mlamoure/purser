import type { ReactNode } from "react";
import { ChevronRight, CircleCheck, Info } from "lucide-react";
import { Button, Input } from "../../components/ui";
import { formatDate } from "../../lib/dates";
import { formatMoney } from "../../lib/money";
import {
  DEFAULT_ACCOUNT,
  accountTally,
  nothingNew,
  rowsToImport,
  total,
  type AccountOut,
  type Preview,
  type Request,
} from "./model";
import { Footer, Notice, count, n } from "./parts";
import type { Step } from "./useImportFlow";

function Line({ tone = "info", children }: { tone?: "info" | "ok"; children: ReactNode }) {
  const Icon = tone === "ok" ? CircleCheck : Info;
  return (
    <li className="flex items-start gap-2.5">
      <Icon aria-hidden className={tone === "ok" ? "mt-0.5 h-4 w-4 shrink-0 text-success" : "mt-0.5 h-4 w-4 shrink-0 text-muted-foreground"} />
      <span>{children}</span>
    </li>
  );
}

function Tile({ value, label }: { value: string; label: string }) {
  return (
    <div className="rounded-lg border border-border bg-card p-3">
      <div className="text-2xl font-bold tracking-tight tabular-nums">{value}</div>
      <div className="text-xs text-muted-foreground">{label}</div>
    </div>
  );
}

/** Step 5: what the import will do, in plain numbers, from a preview of the
 * full request (its counts are the commit's). Overlaps with rows Purser
 * already holds come first; old uncleared rows of a Quicken file are one
 * checkbox and a date. */
export function ReviewStep({
  preview,
  request,
  accounts,
  quicken,
  defaultBefore,
  stale,
  pending,
  held,
  leftOut = [],
  busy,
  error,
  onChange,
  onRecount,
  onGoTo,
  onBack,
  onImport,
  onDone,
  onReplace,
}: {
  preview: Preview;
  request: Request;
  accounts: AccountOut[];
  quicken: boolean;
  /** The date the starting request posts old uncleared rows before, when it
   * suggests posting them: what ticking the box again restores. */
  defaultBefore?: string | null;
  /** The request changed since this preview: count again before importing. */
  stale: boolean;
  /** A preview of the latest change is on its way: its numbers will replace these. */
  pending: boolean;
  /** What still has to be decided before the import (the server would
   * refuse it), each with the step it belongs to. */
  held: { what: string; step: Step }[];
  /** A member's investment accounts the request leaves out (decision 204 (7)). */
  leftOut?: string[];
  busy: boolean;
  error: string | null;
  onChange: (next: Request) => void;
  onRecount: () => void;
  onGoTo: (step: Step) => void;
  onBack: () => void;
  onImport: () => void;
  onDone?: () => void;
  onReplace: () => void;
}) {
  const names = new Map(accounts.flatMap((a) => [[a.path, a.name], [a.id, a.name]] as const));
  // The figure the commit reports for this same request (#1127 review).
  const rows = preview.new_transactions;
  const promoted = total(preview, "promoted");

  if (nothingNew(preview)) {
    return (
      <div className="space-y-4">
        <h2 data-step-heading tabIndex={-1} className="sr-only">
          Review
        </h2>
        <Notice tone="ok" heading="Nothing new in this file">
          {total(preview, "skipped_dedup") === 1 ? "Its one transaction is" : `All ${n(total(preview, "skipped_dedup"))} transactions are`}{" "}
          already in Purser. Importing it again would add nothing.
        </Notice>
        <Footer>
          {onDone && <Button onClick={onDone}>Done</Button>}
          <Button variant={onDone ? "outline" : "default"} onClick={onReplace}>
            Choose another file
          </Button>
        </Footer>
      </div>
    );
  }

  const tally = accountTally(request);
  // New or existing, from the preview's own fields (#1127 review).
  const receiving = preview.accounts.filter((a) => rowsToImport(a.counts) > 0 && !a.investment);
  const label = (a: Preview["accounts"][number]) => (a.name === DEFAULT_ACCOUNT ? "the file's rows" : a.name);
  // Every account the commit creates: register, investment and accounts
  // named only in transfers (each preview row's will_create, each investment
  // plan's).
  const creates = [
    ...new Set([
      ...preview.accounts.filter((a) => a.will_create).map((a) => a.will_create!.name),
      ...(preview.investments?.accounts ?? []).flatMap((a) => (a.plan?.will_create ? [a.plan.will_create.name] : [])),
    ]),
  ];
  const intoExisting = receiving
    .filter((a) => !a.will_create)
    .map((a) =>
      a.found_created
        ? `${names.get(a.found_created) ?? a.found_created} (made by an earlier import, for ${label(a)})`
        : (names.get(a.mapped?.path ?? "") ?? a.mapped?.path ?? label(a)),
    );
  const list = (items: string[]) =>
    items.length <= 5 ? items.join(", ") : `${items.slice(0, 5).join(", ")} and ${n(items.length - 5)} more`;
  const tagged = (created: boolean) =>
    list(
      preview.tags
        .filter((t) => t.created === created)
        .map(
          (t, i) =>
            // Tags somebody has are on other transactions too.
            `${t.name} on ${i ? n(t.transactions) : count(t.transactions, created ? "transaction" : "new transaction")}`,
        ),
    );
  const [newTags, yourTags] = [tagged(true), tagged(false)];
  // A file with nothing to decide opens here, past the reader's notes.
  const noTags = preview.warnings.find((w) => w.code === "tags_not_found");
  const dedup = total(preview, "skipped_dedup");
  const transfers = total(preview, "transfers");
  const oneLeg = total(preview, "one_leg_transfers");
  const cutoff = total(preview, "skipped_cutoff");
  const uncleared = total(preview, "uncleared");
  const posted = total(preview, "old_uncleared_posted");
  const reminders = total(preview, "skipped_scheduled");
  const zero = total(preview, "skipped_zero_amount");
  const created = preview.categories_created.length;
  const invest = (preview.investments?.accounts ?? []).filter((a) => a.plan);
  const rule = request.uncleared_older_than;
  const differing = (preview.accounts ?? []).filter(
    (a) => a.cutoff_check && a.cutoff_check.file_balance !== a.cutoff_check.ledger_balance,
  );

  return (
    <div className="space-y-4">
      {quicken ? (
        <>
          <h2 data-step-heading tabIndex={-1} className="text-lg font-semibold tracking-tight focus:outline-none">
            Here is what the import will do
          </h2>
          <div className={`grid grid-cols-2 gap-3 ${invest.length ? "lg:grid-cols-4" : "lg:grid-cols-3"}`}>
            <Tile value={n(rows)} label={rows === 1 ? "new transaction" : "new transactions"} />
            <Tile value={n(tally.into)} label={`${tally.into === 1 ? "account" : "accounts"} · ${n(tally.created)} new`} />
            <Tile value={n(created)} label={created === 1 ? "new category" : "new categories"} />
            {invest.length > 0 && (
              <Tile
                value={n(invest.length)}
                label={`investment ${invest.length === 1 ? "account" : "accounts"} · ${count(invest.reduce((s, a) => s + a.securities, 0), "security", "securities")}`}
              />
            )}
          </div>
        </>
      ) : (
        <div>
          <h2 data-step-heading tabIndex={-1} className="text-lg font-semibold tracking-tight focus:outline-none">
            {count(rows, "new transaction")}
            {preview.date_range.start && preview.date_range.end
              ? ` from ${formatDate(preview.date_range.start)} to ${formatDate(preview.date_range.end)}`
              : ""}
            {receiving.length ? ` into ${count(receiving.length, "account")}` : ""}.
          </h2>
          <p className="mt-0.5 text-sm text-muted-foreground">
            {created ? `${count(created, "new category", "new categories")} will be made. ` : ""}Check the lines below and
            import.
          </p>
        </div>
      )}

      {(preview.overlaps ?? []).map((o) => (
        <Notice
          key={o.account.path}
          tone="warn"
          heading={`Read this first: ${names.get(o.account.path) ?? o.account.path} may get some months twice`}
        >
          <p>
            It already holds {n(o.held_rows)} rows in {o.months.length} month{o.months.length === 1 ? "" : "s"} this
            file adds {n(o.rows)} to ({o.months.map((m) => m.month).join(", ")}). That is usually an earlier import of
            the same history in another shape. If so, those months will count twice.
          </p>
          <p className="mt-1 text-muted-foreground">
            <button
              type="button"
              className="text-primary underline"
              onClick={() => {
                // The cutoff the preview gives for those months, never a
                // date the page makes up.
                const account_options = { ...request.account_options };
                for (const name of o.file_accounts)
                  account_options[name] = { ...(account_options[name] ?? {}), cutoff: o.cutoff };
                onChange({ ...request, account_options });
              }}
            >
              Import only what is older than {formatDate(o.cutoff)}
            </button>{" "}
            to leave those months to what is there, or go ahead if the rows are different.
          </p>
        </Notice>
      ))}
      {differing.map((a) => (
        <Notice key={a.name} tone="warn" heading={`${a.name}: the file and Purser differ on the day before the feed`}>
          With this cutoff, {formatMoney(a.cutoff_check!.file_balance)} in the file and{" "}
          {formatMoney(a.cutoff_check!.ledger_balance)} in Purser.{" "}
          <button type="button" className="text-primary hover:underline" onClick={() => onGoTo("accounts")}>
            Choose another cutoff
          </button>
        </Notice>
      ))}

      <ul className="space-y-1.5 text-sm">
        {creates.length > 0 && <Line>New accounts: {list(creates)}.</Line>}
        {leftOut.length > 0 && (
          <Line>
            Investment accounts left out: {list(leftOut)}. Only an admin can import holdings: ask an admin to import
            them.
          </Line>
        )}
        {intoExisting.length > 0 && <Line tone="ok">Into accounts you have: {list(intoExisting)}.</Line>}
        {newTags && <Line>New tags: {newTags}.</Line>}
        {yourTags && <Line tone="ok">Tags you have: {yourTags}.</Line>}
        {noTags && <Line>{noTags.message}</Line>}
        {promoted > 0 && (
          <Line tone="ok">
            {count(promoted, "row")} an earlier import left expected {promoted === 1 ? "posts" : "post"} now, marked
            cleared in this file.
          </Line>
        )}
        {dedup > 0 && (
          <Line tone="ok">
            {count(dedup, "row")} already in Purser {dedup === 1 ? "is" : "are"} skipped.
          </Line>
        )}
        {transfers > 0 && (
          <Line tone="ok">
            {count(transfers, "transfer row")} between your accounts book once, both sides linked.
            {oneLeg > 0 && ` ${n(oneLeg)} go to accounts you left out and import one-sided.`}
          </Line>
        )}
        {transfers === 0 && oneLeg > 0 && (
          <Line>{n(oneLeg)} transfers go to accounts you left out and import one-sided.</Line>
        )}
        {receiving.filter((a) => request.account_options[a.name]?.invert).map((a) => {
          const target = a.will_create?.name ?? names.get(a.mapped?.path ?? "") ?? "the file";
          return <Line key={a.name}>Purser will flip the signs of amounts in {a.name === DEFAULT_ACCOUNT ? target : a.name}.</Line>;
        })}
        {cutoff > 0 && (
          <Line>
            {preview.accounts.some((a) => a.cutoff_check)
              ? `Rows from a bank feed's start on are left to the feed (${count(cutoff, "row")}).`
              : `Rows on or after an account's cutoff are not imported (${count(cutoff, "row")}).`}
          </Line>
        )}
        {(rule || defaultBefore) && uncleared + posted > 0 ? (
          <Line>
            {count(uncleared + posted, "row")} {quicken ? "Quicken" : "the file"} never marked cleared.
            <label className="mt-1 flex flex-wrap items-center gap-1.5">
              <input
                type="checkbox"
                checked={!!rule}
                onChange={(e) =>
                  onChange({
                    ...request,
                    uncleared_older_than: e.target.checked
                      ? { before: rule?.before ?? defaultBefore ?? null, action: "post" }
                      : null,
                  })
                }
              />
              Post {stale ? "those" : posted === 1 ? "the 1" : `the ${n(posted)}`} dated before
              <Input
                type="date"
                aria-label="Post uncleared rows dated before"
                className="h-7 w-40 text-xs"
                disabled={!rule}
                value={rule?.before ?? ""}
                onChange={(e) =>
                  onChange({ ...request, uncleared_older_than: { before: e.target.value, action: "post" } })
                }
              />
              as {quicken ? "Quicken" : "the register"} counts them
            </label>
            {!stale && uncleared > 0 && (
              <span className="text-xs text-muted-foreground">
                {uncleared === 1
                  ? `The ${rule ? "newer one lands" : "row lands"} as expected until your bank posts it.`
                  : `The ${n(uncleared)} ${rule ? "newer ones" : "rows"} land as expected until your bank posts them.`}
              </span>
            )}
          </Line>
        ) : (
          uncleared > 0 && (
            <Line>
              {count(uncleared, "row")} {uncleared === 1 ? "lands" : "land"} as expected until the bank posts{" "}
              {uncleared === 1 ? "it" : "them"}.
            </Line>
          )
        )}
        {(reminders > 0 || zero > 0) && (
          <Line>
            Not imported:{" "}
            {[reminders ? `${n(reminders)} Quicken reminders` : null, zero ? `${n(zero)} zero-amount rows` : null]
              .filter(Boolean)
              .join(", ")}
            .
          </Line>
        )}
        {invest.length > 0 && (
          <Line>
            Investments: what {n(invest.length)} account{invest.length === 1 ? "" : "s"} held each day, the file's
            prices and the accounts' cash.
          </Line>
        )}
      </ul>

      <details className="group">
        <summary className="flex cursor-pointer list-none items-center gap-2 text-sm font-semibold">
          <ChevronRight aria-hidden className="h-4 w-4 transition-transform group-open:rotate-90" />
          Per account
        </summary>
        <div className="mt-2 overflow-x-auto">
          <table className="w-full text-sm">
            <thead>
              <tr>
                {["Account", "Rows", "Already in Purser", "Left to feed", "Expected"].map((h, i) => (
                  <th
                    key={h}
                    className={`border-b border-border px-3 py-2 font-medium text-muted-foreground ${i ? "text-right" : "text-left"}`}
                  >
                    {h}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {preview.accounts
                .filter((a) => a.counts.in_file > a.counts.skipped_unmapped + a.counts.skipped_investment)
                .map((a) => (
                  <tr key={a.name}>
                    <td className="border-b border-border px-3 py-2">{a.name === DEFAULT_ACCOUNT ? "The file's rows" : a.name}</td>
                    <td className="border-b border-border px-3 py-2 text-right tabular-nums">{n(rowsToImport(a.counts))}</td>
                    <td className="border-b border-border px-3 py-2 text-right tabular-nums">{n(a.counts.skipped_dedup)}</td>
                    <td className="border-b border-border px-3 py-2 text-right tabular-nums">{n(a.counts.skipped_cutoff)}</td>
                    <td className="border-b border-border px-3 py-2 text-right tabular-nums">{n(a.counts.uncleared)}</td>
                  </tr>
                ))}
            </tbody>
          </table>
        </div>
      </details>

      {held.map((h) => (
        <Notice key={h.what} tone="warn" heading="Decide this before the import">
          {h.what}{" "}
          <button type="button" className="text-primary hover:underline" onClick={() => onGoTo(h.step)}>
            Go to {h.step === "investments" ? "Investments" : h.step === "categories" ? "Categories" : "Accounts"}
          </button>
        </Notice>
      ))}
      {error && (
        <Notice
          tone="error"
          heading={error.startsWith("The connection dropped") ? "The connection dropped" : "Purser refused this import"}
        >
          {error}
        </Notice>
      )}
      <Footer>
        <Button variant="outline" onClick={onBack} disabled={busy}>
          Back
        </Button>
        {stale ? (
          <Button onClick={onRecount} disabled={busy}>
            Count again
          </Button>
        ) : (
          <Button
            onClick={onImport}
            disabled={busy || pending || held.length > 0 || (rows === 0 && promoted === 0) || (!!error && !error.startsWith("The connection dropped"))}
          >
            {rows === 0 && promoted > 0 ? `Post ${count(promoted, "row")}` : `Import ${count(rows, "transaction")}`}
          </Button>
        )}
        <span className="text-xs text-muted-foreground">
          {stale
            ? "Your change needs a fresh count before the import."
            : pending
              ? "Counting your change…"
              : "One step: if anything fails, nothing is imported."}
        </span>
      </Footer>
    </div>
  );
}
