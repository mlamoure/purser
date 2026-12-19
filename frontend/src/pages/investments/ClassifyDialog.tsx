import { useEffect, useId, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { X } from "lucide-react";
import { Button, ErrorText, Input, Label } from "../../components/ui";
import { api, errorDetail } from "../../lib/api";
import { MIX_READS, percentInput } from "../../lib/allocation";
import { assetClassColor, assetClassLabel, MIX_CLASSES } from "../../lib/labels";
import { sumMoney } from "../../lib/money";
import { cn } from "../../lib/utils";

/** The one-click answers: all of one class. */
const WHOLE = ["us_stocks", "international_stocks", "bonds", "cash"] as const;

/** A share as typed: digits with at most one decimal point, or nothing (0). */
const parses = (value: string) => value.trim() === "" || /^\d+(\.\d*)?$|^\.\d+$/.test(value.trim());

/** "What does <symbol> hold?" (#1345, decision 349): all of one class in one
 * click, or a blend of the eight, written with PUT /investments/allocation/mix
 * for the symbol wherever it is held. The blend's shares stay strings, as
 * typed; the total is added up exactly here, and whether it is 100 is the
 * server's to say. Clear removes a stored mix. */
export function ClassifyDialog({ symbol, name, stored, trigger, onClose }: {
  symbol: string;
  name?: string | null;
  /** The stored mix, class to percent; null when there is none. */
  stored: Record<string, string> | null;
  /** Where focus returns when the dialog closes. */
  trigger?: HTMLElement | null;
  onClose: () => void;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const heading = useId();
  const queryClient = useQueryClient();
  const single = stored && Object.keys(stored).length === 1 && WHOLE.some((c) => stored[c] != null);
  const [blend, setBlend] = useState(!!stored && !single);
  const [shares, setShares] = useState<Record<string, string>>(() =>
    Object.fromEntries(MIX_CLASSES.map((c) => [c, stored?.[c] ? percentInput(stored[c]) : ""])));
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    const panel = dialog.current;
    if (!panel) return;
    panel.showModal();
    return () => {
      panel.close();
      if (trigger?.isConnected) trigger.focus();
    };
  }, [trigger]);

  const save = async (mix: Record<string, string> | null) => {
    setSaving(true);
    setError(null);
    const { error: failed } = await api.PUT("/investments/allocation/mix", { body: { symbol, mix } });
    setSaving(false);
    if (failed) {
      setError(errorDetail(failed));
      return;
    }
    await Promise.all(MIX_READS.map((queryKey) => queryClient.invalidateQueries({ queryKey: [...queryKey] })));
    onClose();
  };

  const typed = Object.entries(shares).filter(([, v]) => v.trim() !== "");
  const canSave = typed.length > 0 && Object.values(shares).every(parses);
  const total = percentInput(sumMoney(typed.map(([, v]) => v.trim())));
  // A hint as the shares are typed; whether the mix adds up is the server's
  // to say (its 422), so Save stays enabled.
  const offTotal = typed.length > 0 && total !== "100";

  return (
    <dialog
      ref={dialog}
      aria-labelledby={heading}
      onCancel={(event) => { event.preventDefault(); onClose(); }}
      className="m-auto w-[calc(100%-2rem)] max-w-md rounded-lg border border-border bg-card p-0 text-card-foreground shadow-lg backdrop:bg-foreground/40"
    >
      <div className="space-y-4 p-4 sm:p-5">
        <header className="flex items-start justify-between gap-3">
          <div className="min-w-0 space-y-1">
            <h2 id={heading} className="break-words text-lg font-semibold">What does {symbol} hold?</h2>
            {name && name !== symbol && <p className="break-words text-sm text-muted-foreground">{name}</p>}
          </div>
          <Button type="button" variant="ghost" className="min-h-11 shrink-0 px-2" onClick={onClose}>
            <X aria-hidden="true" className="size-4" /> Close
          </Button>
        </header>
        <div className="flex flex-col gap-1.5">
          {WHOLE.map((c) => (
            <Button key={c} type="button" variant="outline" disabled={saving} className="justify-start gap-2"
              onClick={() => void save({ [c]: "100" })}>
              <span aria-hidden="true" className="inline-block size-2.5 rounded-sm" style={{ background: assetClassColor(c) }} />
              All {c === "us_stocks" ? "US stocks" : assetClassLabel(c).toLowerCase()}
            </Button>
          ))}
          <Button type="button" variant="outline" aria-expanded={blend} className="justify-start text-muted-foreground"
            onClick={() => setBlend((open) => !open)}>
            A blend…
          </Button>
        </div>
        {blend && (
          <form className="space-y-2" aria-label="A blend"
            onSubmit={(event) => {
              event.preventDefault();
              if (canSave) void save(Object.fromEntries(typed.map(([c, v]) => [c, v.trim()])));
            }}>
            <div className="grid grid-cols-[minmax(0,1fr)_6rem] items-center gap-x-3 gap-y-1.5">
              {MIX_CLASSES.map((c) => (
                <div key={c} className="contents">
                  <Label htmlFor={`mix-${c}`} className="flex items-center gap-2 text-sm font-normal">
                    <span aria-hidden="true" className="inline-block size-2.5 rounded-sm" style={{ background: assetClassColor(c) }} />
                    {assetClassLabel(c)}
                  </Label>
                  <span className="flex items-center gap-1">
                    <Input id={`mix-${c}`} inputMode="decimal" className="h-8 text-right tabular-nums"
                      aria-invalid={!parses(shares[c]) || undefined} value={shares[c]}
                      onChange={(event) => setShares((current) => ({ ...current, [c]: event.target.value }))} />
                    <span aria-hidden="true" className="text-sm text-muted-foreground">%</span>
                  </span>
                </div>
              ))}
            </div>
            <p className="flex justify-between border-t border-border pt-2 text-sm font-medium" role="status">
              <span>Total</span>
              <span className={cn("tabular-nums", offTotal && "text-warning")}>{total}%{offTotal && ", not 100%"}</span>
            </p>
            <Button type="submit" size="sm" disabled={!canSave || saving}>Save</Button>
          </form>
        )}
        {error && <ErrorText>{error}</ErrorText>}
        {stored && (
          <Button type="button" variant="outline" size="sm" disabled={saving} onClick={() => void save(null)}>
            Clear
          </Button>
        )}
      </div>
    </dialog>
  );
}
