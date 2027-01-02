/* Add a transaction by hand (#824). The owner: "Manually entered transactions
 * can have a tag until matched. Having this included in the filter makes
 * sense, to find it quickly."
 *
 * A manual transaction counts from its date. A bank row with the same amount
 * within the household's entry match window takes its place (DESIGN §5).
 * The payee is optional and plays no part in the match.
 *
 * Choosing an account in the category picker makes it a transfer (POST
 * /transactions/transfer). With a feed on both accounts it waits for the
 * banks (`expected`: each bank's row arrives and the two are linked into the
 * transfer the entry settles against). With a feed on one side only (a cash
 * withdrawal to an account kept by hand) it is saved `pending`: it counts on
 * both accounts now, and the fed account's bank row joins it when it arrives
 * (decision 223). With no feed on either side it is posted. Amounts stay
 * decimal strings.
 *
 * A saved row answers its transfer candidates (#1229, decision 242): they go
 * straight into the register's list of possible transfers, so the new row
 * shows "Recommended transfer" (its preview names the other side) with Link at once,
 * before the list is read again. */

import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import type { components } from "../../api/schema";
import { api, errorDetail } from "../../lib/api";
import { useLedgerToday } from "../../lib/clock";
import { moneySign } from "../../lib/money";
import CategorySelect from "../CategorySelect";
import { PayeeInput } from "../PayeeInput";
import { Segmented } from "../Segmented";
import { tagIds, type TagBrief } from "../../lib/tags";
import { TagsField } from "../TagsField";
import { addSavedTransferPairs } from "../../lib/savedTransferPairs";
import { Button, ErrorText, Input } from "../ui";

type AccountOut = components["schemas"]["AccountOut"];
type PayeeOut = components["schemas"]["PayeeOut"];
type TransferCandidateOut = components["schemas"]["TransferCandidateOut"];
type SavedTransactionDetail = components["schemas"]["SavedTransactionDetail"];

/** The register's recommendations (the candidate list's shape) for the
 * candidates a save answered: the saved row on `account`, the other side as
 * the answer names it. */
export function savedCandidates(
  saved: Pick<SavedTransactionDetail, "id" | "date" | "amount" | "description" | "transfer_candidates">,
  account: Pick<AccountOut, "name">,
): TransferCandidateOut[] {
  return (saved.transfer_candidates ?? []).map((c) => {
    const mineIn = c.incoming_id === saved.id;
    const mine = { name: account.name, date: saved.date, description: saved.description ?? null };
    const other = { name: c.account_name, date: c.date, description: null };
    const [out, inc] = mineIn ? [other, mine] : [mine, other];
    return {
      outgoing_id: c.outgoing_id,
      incoming_id: c.incoming_id,
      amount: (saved.amount ?? "").replace(/^-/, ""),
      date_gap_days: c.days_apart,
      outgoing_description: out.description,
      incoming_description: inc.description,
      outgoing_account_name: out.name,
      incoming_account_name: inc.name,
      outgoing_date: out.date,
      incoming_date: inc.date,
      suggestion_id: null,
    };
  });
}

/** A positive decimal with at most four places (NUMERIC(20,4)). */
const AMOUNT = /^\d{1,16}(\.\d{1,4})?$/;

type Direction = "out" | "in";

const DIRECTIONS = [
  { value: "out", label: "Money out" },
  { value: "in", label: "Money in" },
] as const;

/** `feed_provider` says an account has a feed, here as everywhere (#1665);
 * `connection_id` only finds the connection. */
type Fed = Pick<AccountOut, "feed_provider" | "type">;

/** Whether an entry on `account` waits for that account's own bank row: a
 * feed, and not a loan or property, which follows the balance its feed
 * reports (decisions 406 and 469; the server's
 * `hand_entries.sends_own_rows`). */
export function sendsOwnRows(account: Fed): boolean {
  return !!account.feed_provider && account.type !== "loan" && account.type !== "property";
}

/** A loan or property with a feed: an entry there waits for no bank row, and
 * stays pending so that one can still match it (decision 469; the server's
 * `due_entries.stays_pending`). */
export function staysPending(account: Fed): boolean {
  return !!account.feed_provider && !sendsOwnRows(account);
}

/** How an entry on `account` is saved: `waits` for the bank's row
 * (`expected`), `posts` now, or, for a transfer with a bank feed on only one
 * of its accounts, `one-side` (`pending`: it counts now and the fed side's
 * bank row joins it). `other` is a transfer's other account. */
export type EntryMode = "waits" | "posts" | "one-side";

const SAVED_AS: Record<EntryMode, "expected" | "posted" | "pending"> = {
  waits: "expected",
  posts: "posted",
  "one-side": "pending",
};

export function entryMode(account: Fed, other?: Fed | null): EntryMode {
  // One question for both: whose bank sends a row for it. An entry on one
  // account asks it of that account, a transfer of each side.
  const here = sendsOwnRows(account);
  if (other === undefined || other === null) return here ? "waits" : "posts";
  const there = sendsOwnRows(other);
  if (here && there) return "waits";
  if (!here && !there) return "posts";
  return "one-side";
}

export function AddTransaction({
  account,
  onDone,
  onCancel,
}: {
  account: AccountOut;
  /** Saved: `waiting` says whether it waits for the bank's row, `ahead`
   * whether it is dated after today (a plan, listed under Upcoming). */
  onDone: (waiting: boolean, ahead: boolean, transfer: boolean) => void;
  onCancel: () => void;
}) {
  const qc = useQueryClient();
  const today = useLedgerToday();
  // The ledger's today until the person picks a date (GET /clock may still be
  // loading when the form opens; the browser's day stands in until it answers).
  const [pickedDate, setDate] = useState<string | null>(null);
  const date = pickedDate ?? today;
  const [payee, setPayee] = useState("");
  const [memo, setMemo] = useState("");
  // Until the person picks a category it is the one last chosen for the payee
  // they took from the list (decision 435), while the field still names it.
  const [listed, setListed] = useState<PayeeOut | null>(null);
  const [pickedCategory, setCategory] = useState("");
  const category = pickedCategory || (listed?.payee === payee ? (listed.category ?? "") : "");
  const [amount, setAmount] = useState("");
  const [direction, setDirection] = useState<Direction>("out");
  const [tags, setTags] = useState<readonly TagBrief[]>([]);
  const [error, setError] = useState<string | null>(null);

  // The picker's own list of transfer targets (the same query, so one fetch):
  // it says whether the other account of a transfer has a feed.
  const targets = useQuery({
    queryKey: ["accounts", "transfer-targets"],
    queryFn: async () => {
      const { data, error: err } = await api.GET("/accounts", {
        params: { query: { include_balances: true, include_hidden: true } },
      });
      if (err) throw new Error(errorDetail(err));
      return data ?? [];
    },
  });
  const transferTo = /^\[(.+)\]$/.exec(category)?.[1] ?? null;
  // undefined while the accounts load: a transfer's mode is not known yet.
  const other = transferTo ? (targets.data ?? []).find((a) => a.path === transferTo) : null;
  const mode = transferTo && !other ? null : entryMode(account, other);
  const waiting = mode === "waits";
  const trimmed = amount.trim();
  // A transfer's mode is unknown until its other account has loaded.
  const valid = !!date && category !== "" && AMOUNT.test(trimmed) && moneySign(trimmed) !== 0 && mode !== null;
  // The account of a one-feed transfer that has the feed.
  const fedName = sendsOwnRows(account) ? account.name : other?.name;

  const save = useMutation({
    mutationFn: async () => {
      const status = transferTo ? SAVED_AS[mode ?? "posts"] : date > today ? "expected" : "pending";
      const text = {
        ...(payee.trim() ? { payee: payee.trim() } : {}),
        ...(memo.trim() ? { memo: memo.trim() } : {}),
        ...(tags.length > 0 ? { tags: tagIds(tags) } : {}),
      };
      if (transferTo) {
        const [from_account, to_account] =
          direction === "out" ? [account.path, transferTo] : [transferTo, account.path];
        const { error: err } = await api.POST("/transactions/transfer", {
          body: { from_account, to_account, amount: trimmed, date, status, ...text },
        });
        if (err) throw new Error(errorDetail(err));
        return;
      }
      const { data, error: err } = await api.POST("/transactions", {
        body: {
          account: account.path,
          category,
          amount: direction === "out" ? `-${trimmed}` : trimmed,
          date,
          status,
          ...text,
        },
      });
      if (err) throw new Error(errorDetail(err));
      return data;
    },
    onSuccess: (saved) => {
      setError(null);
      // The saved row shows its transfer recommendation at once (decision
      // 242), in every register that lists it, until its card exists.
      addSavedTransferPairs(qc, saved ? savedCandidates(saved, account) : []);
      // Everything a new row can move (the forecast, budgets, net worth,
      // proposed matches, the sidebar's attention count...), as a row action does.
      qc.invalidateQueries();
      onDone(waiting, date > today, !!transferTo);
    },
    onError: (e) => setError(e.message),
  });

  return (
    <form
      aria-label="Add transaction"
      className="space-y-3 border-b border-border bg-background px-4 py-4 text-sm sm:px-6"
      onSubmit={(e) => {
        e.preventDefault();
        if (valid) save.mutate();
      }}
    >
      <div className="flex flex-wrap items-end gap-3">
        <label className="flex flex-col gap-1 text-xs text-muted-foreground">
          Date
          <Input className="h-9 w-40" type="date" required value={date} onChange={(e) => setDate(e.target.value)} />
        </label>
        <label className="flex min-w-40 grow flex-col gap-1 text-xs text-muted-foreground sm:max-w-56">
          Payee (optional)
          <PayeeInput className="h-9" autoFocus account={account.path} value={payee} onChange={setPayee} onChoose={setListed} />
        </label>
        <label className="flex min-w-40 grow flex-col gap-1 text-xs text-muted-foreground sm:max-w-64">
          Memo (optional)
          <Input className="h-9" maxLength={500} value={memo} onChange={(e) => setMemo(e.target.value)} />
        </label>
      </div>
      <div className="flex flex-wrap items-end gap-3">
        <label className="flex min-w-52 flex-col gap-1 text-xs text-muted-foreground">
          Category or account
          <CategorySelect
            value={category}
            currentAccountPath={account.path}
            direction={direction === "in" ? "credit" : "debit"}
            onChange={setCategory}
            aria-label="Category or account"
            className="h-9 text-sm"
          />
        </label>
        <div className="flex flex-col gap-1 text-xs text-muted-foreground">
          <span>Direction</span>
          <Segmented label="Direction" options={DIRECTIONS} value={direction} onChange={setDirection} className="self-start" />
        </div>
        <label className="flex flex-col gap-1 text-xs text-muted-foreground">
          Amount
          <Input
            className="h-9 w-32 text-right"
            inputMode="decimal"
            placeholder="0.00"
            aria-invalid={trimmed !== "" && !AMOUNT.test(trimmed)}
            value={amount}
            onChange={(e) => setAmount(e.target.value)}
          />
        </label>
        <TagsField label="Tags (optional)" className="min-w-52 grow sm:max-w-72" value={tags} onChange={setTags} />
        <Button type="submit" disabled={!valid || save.isPending}>
          {save.isPending ? "Saving…" : "Save"}
        </Button>
        <Button type="button" variant="ghost" onClick={onCancel}>
          Cancel
        </Button>
      </div>
      <p className="text-xs text-muted-foreground">
        {mode === "waits" &&
          (transferTo
            ? "Both accounts have a bank feed, so the transfer waits for both bank transactions before it counts."
            : "The manual transaction counts from its date. When the bank’s transaction matches, it takes the entry’s place.")}
        {mode === "one-side" &&
          `Only ${fedName}'s bank sends a transaction for this transfer, so it counts on both accounts now; ${fedName}'s bank transaction joins it when it arrives.`}
        {mode === "posts" &&
          (transferTo
            ? "Neither account's bank sends a transaction for this transfer, so it is posted and counts in both balances now."
            : "The manual transaction counts from its date.")}
        {trimmed !== "" && !AMOUNT.test(trimmed) && " Enter an amount such as 25.00, without a sign."}
      </p>
      {error && <ErrorText>{error}</ErrorText>}
    </form>
  );
}
