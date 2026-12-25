/* A payee field that completes from the payees the ledger has (#1591,
 * decision 435): a text box with a list under it, everywhere a person types a
 * payee. Any name can be typed; the list only saves typing. `GET /payees`
 * orders it, the account's own payees first. The list is in a portal, so a
 * wrapping <label> never reads it as the field's name and a scrolling table
 * never cuts it off. */

import { useEffect, useId, useState } from "react";
import type { components } from "../api/schema";
import { api } from "../lib/api";
import { cn } from "../lib/utils";
import { Popover, PopoverAnchor, PopoverContent } from "./Popover";
import { Input } from "./ui";

type PayeeOut = components["schemas"]["PayeeOut"];

/** A pause in typing before the payees are asked for. */
const PAUSE_MS = 150;
const SHOWN = 8;

export function PayeeInput({
  value,
  onChange,
  onChoose,
  account,
  ...input
}: Omit<React.ComponentProps<typeof Input>, "value" | "onChange"> & {
  value: string;
  /** The field's text: typed, or a payee chosen from the list. */
  onChange: (payee: string) => void;
  /** A payee was chosen from the list (after `onChange`). */
  onChoose?: (payee: PayeeOut) => void;
  /** The form's account, by path or id: its payees come first. */
  account?: string;
}) {
  const listId = useId();
  // Only typing opens the list: never a payee the form opened with.
  const [completing, setCompleting] = useState(false);
  const [payees, setPayees] = useState<PayeeOut[]>([]);
  // The payee Down and Up moved to; -1 is the text as typed.
  const [active, setActive] = useState(-1);
  const q = value.trim();
  const open = completing && payees.length > 0;
  const optionId = (i: number) => `${listId}-${i}`;

  // Read outside a query on purpose: each text is asked for once and never
  // again when the ledger changes. Older text's answer is aborted.
  useEffect(() => {
    if (!completing || !q) return;
    const asked = new AbortController();
    const timer = setTimeout(async () => {
      const found = await api
        .GET("/payees", {
          params: { query: { q, limit: SHOWN, ...(account ? { account } : {}) } },
          signal: asked.signal,
        })
        // No list is the right answer to a failed read: the field still works.
        .catch(() => null);
      if (asked.signal.aborted) return;
      setPayees(found?.data?.items ?? []);
      setActive(-1);
    }, PAUSE_MS);
    return () => {
      clearTimeout(timer);
      asked.abort();
    };
  }, [completing, q, account]);

  const close = () => {
    setCompleting(false);
    setActive(-1);
  };
  const choose = (payee: PayeeOut) => {
    close();
    setPayees([]);
    onChange(payee.payee);
    onChoose?.(payee);
  };

  const onKeyDown = (event: React.KeyboardEvent<HTMLInputElement>) => {
    // Enter and the arrows belong to an input method while it composes.
    if (event.nativeEvent.isComposing) return;
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      if (!q) return;
      event.preventDefault();
      if (!open) {
        setCompleting(true);
        return;
      }
      // Around the list and through the text as typed (-1).
      const stops = payees.length + 1;
      const step = event.key === "ArrowDown" ? 1 : -1;
      setActive((i) => ((i + 1 + step + stops) % stops) - 1);
    } else if (open && active >= 0 && (event.key === "Enter" || event.key === "Tab")) {
      // Enter chooses in place of sending the form; Tab chooses and moves on.
      if (event.key === "Enter") event.preventDefault();
      choose(payees[active]);
    }
  };

  return (
    <Popover open={open} onOpenChange={(next) => !next && close()}>
      <PopoverAnchor asChild>
        <Input
          {...input}
          role="combobox"
          autoComplete="off"
          aria-autocomplete="list"
          aria-expanded={open}
          aria-controls={open ? listId : undefined}
          aria-activedescendant={open && active >= 0 ? optionId(active) : undefined}
          value={value}
          onChange={(event) => {
            onChange(event.target.value);
            setActive(-1);
            setCompleting(true);
            if (!event.target.value.trim()) setPayees([]);
          }}
          onKeyDown={onKeyDown}
          onBlur={() => {
            close();
            setPayees([]);
          }}
        />
      </PopoverAnchor>
      <PopoverContent
        id={listId}
        role="listbox"
        aria-label="Payees"
        align="start"
        className="min-w-[max(12rem,var(--radix-popover-trigger-width))] max-w-80 p-1"
        // The focus stays in the field, whose blur closes the list.
        onOpenAutoFocus={(event) => event.preventDefault()}
        onCloseAutoFocus={(event) => event.preventDefault()}
        onInteractOutside={(event) => event.preventDefault()}
      >
        {payees.map((payee, i) => (
          <div
            key={payee.payee}
            id={optionId(i)}
            role="option"
            aria-selected={i === active}
            className={cn(
              "cursor-default select-none break-words rounded-md px-2 py-1.5 hover:bg-muted",
              i === active && "bg-muted",
            )}
            onMouseDown={(event) => event.preventDefault()}
            onClick={() => choose(payee)}
          >
            {payee.payee}
          </div>
        ))}
      </PopoverContent>
    </Popover>
  );
}
