import { Link } from "react-router-dom";
import { ArrowUpRight, Bell, ChevronRight, Link2, TrendingUp } from "lucide-react";
import { Button } from "../../components/ui";
import { ATTENTION_PAGE } from "../../lib/attention";
import { formatDate } from "../../lib/dates";
import { formatMoney } from "../../lib/money";
import { type AccountOut, type Result } from "./model";
import { Footer, Notice, count, n } from "./parts";

/** While the one commit request runs: a busy bar (the import reports no
 * progress, decision 204) and what to expect. */
export function Importing({ rows }: { rows: number }) {
  return (
    <div className="space-y-4" role="status" aria-live="polite">
      <div className="text-lg font-semibold">Sending the file and importing {count(rows, "transaction")}…</div>
      <div
        role="progressbar"
        aria-label="Importing"
        aria-busy="true"
        className="h-2 overflow-hidden rounded-full bg-muted"
      >
        <div className="h-full w-full animate-pulse rounded-full bg-primary/40" />
      </div>
      <p className="text-sm text-muted-foreground">
        A large file takes a few minutes. Keep this page open; if the connection drops, the import still finishes and
        running it again adds nothing.
      </p>
    </div>
  );
}

/** Step 6: what landed, which accounts match Quicken's year-end balances and
 * which differ, and what to do next. Only the lines that apply are shown. */
export function ResultStep({
  result,
  accounts,
  leftOut = [],
  onDone,
  doneLabel,
  onAnother,
}: {
  result: Result;
  accounts: AccountOut[];
  /** A member's investment accounts left out (decision 204 (7)). */
  leftOut?: string[];
  onDone: () => void;
  doneLabel: string;
  onAnother: () => void;
}) {
  const created = result.accounts_created ?? [];
  const reconciliation = result.reconciliation ?? [];
  const differs = reconciliation.filter((r) => r.status === "differs");
  const matching = reconciliation.filter((r) => r.status === "matches" || r.status === "explained");
  const leftOpen = result.left_open ?? [];
  const closed = result.closed ?? [];
  const noFeed = accounts.filter((a) => created.includes(a.path) && !a.feed_provider && !a.is_virtual);
  const unpaired = result.transfers_unpaired?.count ?? 0;
  const investments = result.investments;
  const tags = result.tags.filter((t) => t.created).length;
  const made = [
    created.length ? count(created.length, "account") : null,
    result.categories_created.length ? count(result.categories_created.length, "category", "categories") : null,
    tags ? count(tags, "tag") : null,
  ].filter(Boolean);
  const madeCount = created.length + result.categories_created.length + tags;

  const firstDiff = (r: (typeof differs)[number]) =>
    r.balances.find((b) => b.difference !== null && !/^-?0(\.0+)?$/.test(b.difference));

  return (
    <div className="space-y-5">
      <Notice
        tone="ok"
        heading={
          <h2 data-step-heading tabIndex={-1} className="focus:outline-none">
            {result.new_transactions === 0 && result.promoted > 0
              ? `Posted ${count(result.promoted, "transaction")} already in Purser`
              : `Imported ${count(result.new_transactions, "new transaction")}`}
          </h2>
        }
      >
        {made.join(", ").replace(/, (?=[^,]*$)/, " and ")}
        {madeCount === 1 ? " was created. " : ""}
        {madeCount > 1 ? " were created. " : ""}
        {closed.length ? `${count(closed.length, "account")} closed in Quicken ${closed.length === 1 ? "is" : "are"} closed here too. ` : ""}
        {result.promoted > 0 && result.new_transactions > 0
          ? `${count(result.promoted, "transaction")} already in Purser ${result.promoted === 1 ? "was" : "were"} posted. `
          : ""}
        {leftOut.length > 0
          ? `Investment accounts left out: ${leftOut.join(", ")}. Only an admin can import holdings: ask an admin to import them.`
          : ""}
      </Notice>

      {reconciliation.length > 0 && (
        <section>
          <h2 className="mb-2 text-base font-semibold">Checked against Quicken</h2>
          <p className="mb-2 text-sm">
            {count(matching.length, "account")} {matching.length === 1 ? "matches" : "match"} Quicken's balance at every year end.
            {differs.length > 0 && (
              <>
                {" "}
                <strong>
                  {n(differs.length)} {differs.length === 1 ? "differs" : "differ"}
                </strong>
              </>
            )}
            {leftOpen.length > 0 && `${differs.length ? "," : ""} and ${n(leftOpen.length)} stay${leftOpen.length === 1 ? "s" : ""} open`}
            {differs.length || leftOpen.length ? ":" : ""}
          </p>
          {(differs.length > 0 || leftOpen.length > 0) && (
            <div className="overflow-x-auto">
              <table className="w-full text-sm">
                <thead>
                  <tr>
                    {["Account", "Where", "Quicken", "Purser", "Difference", ""].map((h, i) => (
                      <th
                        key={i}
                        className={`border-b border-border px-3 py-2 font-medium text-muted-foreground ${i >= 2 && i <= 4 ? "text-right" : "text-left"}`}
                      >
                        {h}
                      </th>
                    ))}
                  </tr>
                </thead>
                <tbody>
                  {differs.map((r) => {
                    const b = firstDiff(r);
                    return (
                      <tr key={r.file_account}>
                        <td className="border-b border-border px-3 py-2">{r.file_account}</td>
                        <td className="border-b border-border px-3 py-2">{b ? formatDate(b.as_of) : "—"}</td>
                        <td className="border-b border-border px-3 py-2 text-right tabular-nums">{b ? formatMoney(b.file_balance) : "—"}</td>
                        <td className="border-b border-border px-3 py-2 text-right tabular-nums">{b ? formatMoney(b.ledger_balance) : "—"}</td>
                        <td className="border-b border-border px-3 py-2 text-right tabular-nums">{b ? formatMoney(b.difference) : "—"}</td>
                        <td className="border-b border-border px-3 py-2">
                          {r.account && <Link to={`/accounts/${r.account.id}`} className="text-primary underline">Open register</Link>}
                        </td>
                      </tr>
                    );
                  })}
                  {leftOpen.map((o) => (
                    <tr key={o.file_account}>
                      <td className="border-b border-border px-3 py-2">{o.file_account}</td>
                      <td className="border-b border-border px-3 py-2">Closed in Quicken</td>
                      <td colSpan={3} className="border-b border-border px-3 py-2 text-sm text-muted-foreground">
                        Left open: {o.reason === "balance" ? `it holds ${formatMoney(o.balance)}` : (o.detail ?? o.reason)}
                      </td>
                      <td className="border-b border-border px-3 py-2" />
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </section>
      )}

      {(result.uncategorized > 0 || unpaired > 0 || noFeed.length > 0 || investments) && (
        <section>
          <h2 className="mb-2 text-base font-semibold">What to do next</h2>
          <ul className="space-y-1.5 text-sm">
            {result.uncategorized > 0 && (
              <li className="flex items-start gap-2.5">
                <Bell aria-hidden className="mt-0.5 h-4 w-4 shrink-0 text-muted-foreground" />
                <span>
                  <Link to={ATTENTION_PAGE} className="text-primary underline">
                    Categorize {count(result.uncategorized, "transaction")} that came without a category
                  </Link>{" "}
                  <span className="text-muted-foreground">
                    · Needs attention groups them by payee, and your agent can do it in one pass
                  </span>
                </span>
              </li>
            )}
            {unpaired > 0 && (
              <li className="flex items-start gap-2.5">
                <ArrowUpRight aria-hidden className="mt-0.5 h-4 w-4 shrink-0 text-muted-foreground" />
                <span>
                  <Link to={ATTENTION_PAGE} className="text-primary underline">
                    Pair {count(unpaired, "one-sided transfer")}
                  </Link>{" "}
                  <span className="text-muted-foreground">· a likely match is listed for each</span>
                </span>
              </li>
            )}
            {noFeed.length > 0 && (
              <li className="flex items-start gap-2.5">
                <Link2 aria-hidden className="mt-0.5 h-4 w-4 shrink-0 text-muted-foreground" />
                <span>
                  <Link to="/settings/connections" className="text-primary underline">
                    Connect your bank feed
                  </Link>{" "}
                  for new activity{" "}
                  <span className="text-muted-foreground">
                    · {n(noFeed.length)} new account{noFeed.length === 1 ? " has" : "s have"} none yet
                  </span>
                </span>
              </li>
            )}
            {investments && (
              <li className="flex items-start gap-2.5">
                <TrendingUp aria-hidden className="mt-0.5 h-4 w-4 shrink-0 text-muted-foreground" />
                <span>
                  <Link to="/investments" className="text-primary underline">
                    Look at Investments
                  </Link>{" "}
                  <span className="text-muted-foreground">· check the holdings and any split Quicken downloaded</span>
                </span>
              </li>
            )}
          </ul>
        </section>
      )}

      <details className="group">
        <summary className="flex cursor-pointer list-none items-center gap-2 text-sm font-semibold">
          <ChevronRight aria-hidden className="h-4 w-4 transition-transform group-open:rotate-90" />
          Every number, per account
        </summary>
        <div className="mt-2 overflow-x-auto">
          <table className="w-full text-sm">
            <thead>
              <tr>
                {["File account", "Imported", "Transfers", "One-sided", "Expected", "Already in Purser", "Left to feed"].map(
                  (h, i) => (
                    <th
                      key={h}
                      className={`border-b border-border px-3 py-2 font-medium text-muted-foreground ${i ? "text-right" : "text-left"}`}
                    >
                      {h}
                    </th>
                  ),
                )}
              </tr>
            </thead>
            <tbody>
              {Object.entries(result.per_account).map(([name, c]) => (
                <tr key={name}>
                  <td className="border-b border-border px-3 py-2">{name === "__default__" ? "The file's rows" : name}</td>
                  {[c.would_import, c.transfers, c.one_leg_transfers, c.uncleared, c.skipped_dedup, c.skipped_cutoff].map(
                    (v, i) => (
                      <td key={i} className="border-b border-border px-3 py-2 text-right tabular-nums">
                        {n(v)}
                      </td>
                    ),
                  )}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </details>

      <Footer>
        <Button onClick={onDone}>{doneLabel}</Button>
        <Button variant="outline" onClick={onAnother}>
          Import another file
        </Button>
      </Footer>
    </div>
  );
}
