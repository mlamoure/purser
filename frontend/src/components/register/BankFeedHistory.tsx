import { useId } from "react";
import { Input } from "../ui";

export type HistoryChoice = { mode: "available" | "specific"; date: string };

export function historyChoice(date: string | null | undefined): HistoryChoice {
  return date ? { mode: "specific", date } : { mode: "available", date: "" };
}

export function BankFeedHistory({ value, onChange, disabled }: {
  value: HistoryChoice;
  onChange: (value: HistoryChoice) => void;
  disabled?: boolean;
}) {
  const id = useId();
  return (
    <fieldset disabled={disabled} className="space-y-2 text-sm">
      <legend className="mb-2 font-medium">Transaction history</legend>
      <label className="flex items-center gap-2">
        <input type="radio" name={id} checked={value.mode === "available"}
          onChange={() => onChange({ ...value, mode: "available" })} />
        Available history
      </label>
      <label className="flex items-center gap-2">
        <input type="radio" name={id} checked={value.mode === "specific"}
          onChange={() => onChange({ ...value, mode: "specific" })} />
        Specific start date
      </label>
      {value.mode === "specific" && (
        <label className="block space-y-1">
          <span>Import transactions from</span>
          <Input className="max-w-48" type="date" value={value.date} required
            onChange={(event) => onChange({ ...value, date: event.target.value })} />
        </label>
      )}
    </fieldset>
  );
}

export const historyWarning =
  "Purser can import transactions dated on or after this date when the provider has them. Check for overlap with existing entries or a gap in your register.";
