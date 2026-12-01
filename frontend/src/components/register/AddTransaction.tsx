/* Add a transaction by hand (#824). The owner: "Manually entered transactions
 * can have a tag until matched. Having this included in the filter makes
 * sense, to find it quickly."
 *
 * On an account a bank feed fills, the entry is saved as `expected`: it stays
 * out of the balance, tagged "Manual entry", until the matching engine
 * settles it against the bank's row (DESIGN §5). On an account with no feed
 * there is no bank row to wait for, so it is saved as `posted`. The payee is
 * required for an entry that waits: the matcher finds the bank's row mostly
 * by it.
 *
 * Choosing an account in the category picker makes it a transfer (POST
 * /transactions/transfer). It waits for the bank only when both accounts have
 * a feed (each bank's row arrives and the two are linked into the transfer
 * the entry settles against). With a feed on one side only the matcher would
 * settle the entry against that side's one-sided row and the other account
 * would never get its side, so the form does not save it: it says to wait for
 * the bank's row and make that row the transfer. The server refuses the same
 * row from every path, in these words (DESIGN §5). With no feed on either side
 * it is posted. Amounts stay decimal strings. */

import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import type { components } from "../../api/schema";
import { api, errorDetail } from "../../lib/api";
import { useLedgerToday } from "../../lib/clock";
import { moneySign } from "../../lib/money";
import CategorySelect from "../CategorySelect";
import { Segmented } from "../Segmented";
import { Button, ErrorText, Input } from "../ui";

type AccountOut = components["schemas"]["AccountOut"];

/** A positive decimal with at most four places (NUMERIC(20,4)). */
const AMOUNT = /^\d{1,16}(\.\d{1,4})?$/;

type Direction = "out" | "in";

const DIRECTIONS = [
  { value: "out", label: "Money out" },
  { value: "in", label: "Money in" },
] as const;

type Fed = Pick<AccountOut, "connection_id">;

/** How an entry on `account` is saved: `waits` for the bank's row
 * (`expected`), `posts` now, or, for a transfer with a bank feed on only one
 * of its accounts, `one-side` (not saved). `other` is a transfer's other
 * account. */
export function entryMode(account: Fed, other?: Fed | null): "waits" | "posts" | "one-side" {
  const here = !!account.connection_id;
  if (other === undefined || other === null) return here ? "waits" : "posts";
  const there = !!other.connection_id;
  if (here && there) return "waits";
  if (!here && !there) return "posts";
  return "one-side";
}

/** What to do instead of entering a transfer with a bank feed on one side
 * only: wait for the fed account's bank row and make it the transfer, with
 * the category that row's picker offers ("Transfer to X" on money out). */
function oneSideAdvice(account: AccountOut, other: AccountOut, direction: Direction) {
  const hereFed = !!account.connection_id;
  const fed = hereFed ? account : other;
  const unfed = hereFed ? other : account;
  // Money out of this account is money out on the fed side when the fed
  // side is this account, and money in on the other side otherwise.
  const fedOut = (direction === "out") === hereFed;
  const choice = `${fedOut ? "Transfer to" : "Transfer from"} ${unfed.name}`;
  return `Only ${fed.name} has a bank feed, so this can't wait for the bank. When the bank's row arrives on ${fed.name}, choose “${choice}” as its category.`;
}

export function AddTransaction({
  account,
  onDone,
  onCancel,
}: {
  account: AccountOut;
  /** Saved: `waiting` says whether it waits for the bank's row. */
  onDone: (waiting: boolean) => void;
  onCancel: () => void;
}) {
  const qc = useQueryClient();
  const today = useLedgerToday();
  // The ledger's today until the person picks a date (GET /clock may still be
  // loading when the form opens; the browser's day stands in until it answers).
  const [pickedDate, setDate] = useState<string | null>(null);
  const date = pickedDate ?? today;
  const [payee, setPayee] = useState("");
  const [description, setDescription] = useState("");
  const [category, setCategory] = useState("");
  const [amount, setAmount] = useState("");
  const [direction, setDirection] = useState<Direction>("out");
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
  const valid =
    !!date &&
    category !== "" &&
    AMOUNT.test(trimmed) &&
    moneySign(trimmed) !== 0 &&
    (mode === "posts" || (mode === "waits" && payee.trim() !== ""));

  const save = useMutation({
    mutationFn: async () => {
      const status = waiting ? "expected" : "posted";
      const text = {
        ...(payee.trim() ? { payee: payee.trim() } : {}),
        ...(description.trim() ? { description: description.trim() } : {}),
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
      const { error: err } = await api.POST("/transactions", {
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
    },
    onSuccess: () => {
      setError(null);
      // Everything a new row can move (the forecast, budgets, net worth,
      // proposed matches, the sidebar's attention count...), as a row action does.
      qc.invalidateQueries();
      onDone(waiting);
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
          {waiting ? "Payee (required)" : "Payee (optional)"}
          <Input
            className="h-9"
            autoFocus
            required={waiting}
            value={payee}
            onChange={(e) => setPayee(e.target.value)}
          />
        </label>
        <label className="flex min-w-40 grow flex-col gap-1 text-xs text-muted-foreground sm:max-w-64">
          Description (optional)
          <Input className="h-9" value={description} onChange={(e) => setDescription(e.target.value)} />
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
        <Button type="submit" disabled={!valid || save.isPending}>
          {save.isPending ? "Saving…" : "Save"}
        </Button>
        <Button type="button" variant="ghost" onClick={onCancel}>
          Cancel
        </Button>
      </div>
      {mode === "one-side" && other ? (
        <p role="alert" className="text-xs text-warning">
          {oneSideAdvice(account, other, direction)}
        </p>
      ) : (
        <p className="text-xs text-muted-foreground">
          {mode === "waits" &&
            (transferTo
              ? "Both accounts have a bank feed, so the transfer waits for the banks: tagged “Manual entry”, it stays out of both balances until their rows arrive and match it."
              : "A bank feed fills this account, so the entry waits for the bank: tagged “Manual entry”, it stays out of the balance until the bank's row arrives and matches it by its payee.")}
          {mode === "posts" &&
            (transferTo
              ? "Neither account has a bank feed, so the transfer is posted and counts in both balances now."
              : "No bank feed fills this account, so the entry is posted and counts in the balance now.")}
          {trimmed !== "" && !AMOUNT.test(trimmed) && " Enter an amount such as 25.00, without a sign."}
        </p>
      )}
      {error && <ErrorText>{error}</ErrorText>}
    </form>
  );
}
