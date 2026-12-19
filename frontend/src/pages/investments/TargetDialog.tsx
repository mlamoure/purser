import { useEffect, useId, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { X } from "lucide-react";
import { Button, ErrorText, Input, Label } from "../../components/ui";
import { api, errorDetail } from "../../lib/api";
import { percentInput, type AllocationScope } from "../../lib/allocation";
import { assetClassColor, assetClassLabel, MIX_CLASSES } from "../../lib/labels";
import { sumMoney } from "../../lib/money";
import { cn } from "../../lib/utils";

/** A share as typed: digits with at most one decimal point, or nothing (0). */
const parses = (value: string) => value.trim() === "" || /^\d+(\.\d*)?$|^\.\d+$/.test(value.trim());

/** "100" -> "100.0", "98.5" -> "98.5": the total at one place at least, as
 * shares are shown; more places when the shares carry them. */
const totalText = (total: string) => {
  const [whole, frac = ""] = percentInput(total).split(".");
  return `${whole}.${frac || "0"}`;
};

/** The person's target asset mix for a scope (#1347, decision 373): the
 * eight classes as percents, written with PUT /investments/allocation/target
 * for that scope alone. The shares stay strings as typed; the total is added
 * up exactly here (`sumMoney`) and whether it is 100 is the server's to say
 * (its 422, shown as its sentence), so Save stays enabled. Clear target
 * removes it. Nothing is pre-filled: the target is the person's. */
export function TargetDialog({ scope, scopeName, stored, trigger, onClose }: {
  /** The scope: all accounts ({}), a group or one account; never a tax type. */
  scope: Pick<AllocationScope, "group" | "account">;
  /** The scope in words: "All accounts", "Retirement", an account's name. */
  scopeName: string;
  /** The stored target, class to percent; null when there is none. */
  stored: Record<string, string> | null;
  /** Where focus returns when the dialog closes. */
  trigger?: HTMLElement | null;
  onClose: () => void;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const heading = useId();
  const queryClient = useQueryClient();
  const [shares, setShares] = useState<Record<string, string>>(() =>
    Object.fromEntries(MIX_CLASSES.map((c) => [c, stored?.[c] && Number(stored[c]) ? percentInput(stored[c]) : ""])));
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
    const keys = {
      ...(scope.account ? { account_id: scope.account } : {}),
      ...(scope.group ? { group: scope.group } : {}),
    };
    const { error: failed } = await api.PUT("/investments/allocation/target", { body: { ...keys, mix } });
    setSaving(false);
    if (failed) {
      setError(errorDetail(failed));
      return;
    }
    await queryClient.invalidateQueries({ queryKey: ["allocation"] });
    onClose();
  };

  const typed = Object.entries(shares).filter(([, v]) => v.trim() !== "");
  const canSave = typed.length > 0 && Object.values(shares).every(parses);
  const total = sumMoney(typed.map(([, v]) => v.trim()));
  // A hint as the shares are typed; the rule is the server's.
  const offTotal = typed.length > 0 && percentInput(total) !== "100";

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
            <h2 id={heading} className="break-words text-lg font-semibold">Target for {scopeName}</h2>
            <p className="text-sm text-muted-foreground">
              Your own mix for this scope, adding up to 100%. The Allocation tab shows how far each class is from it.
            </p>
          </div>
          <Button type="button" variant="ghost" className="min-h-11 shrink-0 px-2" onClick={onClose}>
            <X aria-hidden="true" className="size-4" /> Close
          </Button>
        </header>
        <form className="space-y-2" aria-label="Target"
          onSubmit={(event) => {
            event.preventDefault();
            if (canSave) void save(Object.fromEntries(typed.map(([c, v]) => [c, v.trim()])));
          }}>
          <div className="grid grid-cols-[minmax(0,1fr)_6rem] items-center gap-x-3 gap-y-1.5">
            {MIX_CLASSES.map((c) => (
              <div key={c} className="contents">
                <Label htmlFor={`target-${c}`} className="flex items-center gap-2 text-sm font-normal">
                  <span aria-hidden="true" className="inline-block size-2.5 rounded-sm" style={{ background: assetClassColor(c) }} />
                  {assetClassLabel(c)}
                </Label>
                <span className="flex items-center gap-1">
                  <Input id={`target-${c}`} inputMode="decimal" className="h-8 text-right tabular-nums"
                    aria-invalid={!parses(shares[c]) || undefined} value={shares[c]}
                    onChange={(event) => setShares((current) => ({ ...current, [c]: event.target.value }))} />
                  <span aria-hidden="true" className="text-sm text-muted-foreground">%</span>
                </span>
              </div>
            ))}
          </div>
          <p className="flex justify-between border-t border-border pt-2 text-sm font-medium" role="status">
            <span>Total</span>
            <span className={cn("tabular-nums", offTotal && "text-warning")}>{totalText(total)}%{offTotal && ", not 100%"}</span>
          </p>
          <div className="flex flex-wrap gap-2">
            <Button type="submit" size="sm" disabled={!canSave || saving}>Save</Button>
            {stored && (
              <Button type="button" variant="outline" size="sm" disabled={saving} onClick={() => void save(null)}>
                Clear target
              </Button>
            )}
          </div>
        </form>
        {error && <ErrorText>{error}</ErrorText>}
      </div>
    </dialog>
  );
}
