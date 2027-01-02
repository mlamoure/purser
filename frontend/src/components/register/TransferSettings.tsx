import { useId, useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import type { components } from "../../api/schema";
import { api, errorDetail } from "../../lib/api";
import { Button, ErrorText } from "../ui";

type Setting = components["schemas"]["TransferAlert"];

export function TransferSettings({ accountId, setting, onClose }: {
  accountId: string;
  setting: Setting;
  onClose: () => void;
}) {
  const id = useId();
  const qc = useQueryClient();
  const [choice, setChoice] = useState<Setting["days"] | null>(null);
  const save = useMutation({
    mutationFn: async (days: Setting["days"]) => {
      const { error } = await api.PATCH("/accounts/{account_id}", {
        params: { path: { account_id: accountId } },
        body: { transfer_alert_days: days },
      });
      if (error) throw new Error(errorDetail(error));
    },
    onSuccess: () => {
      void qc.invalidateQueries();
      onClose();
    },
  });
  return (
    <form className="space-y-4" onSubmit={(event) => {
      event.preventDefault();
      if (choice === null) onClose();
      else save.mutate(choice);
    }}>
      <div className="flex flex-wrap items-center justify-between gap-3">
        <label htmlFor={id} className="text-sm font-medium">Tell me if a transfer hasn&apos;t arrived after</label>
        <select id={id} className="h-9 rounded-md border border-border bg-card px-2 text-sm"
          value={choice ?? setting.days} disabled={save.isPending}
          onChange={(event) => setChoice(setting.choices.find((option) => String(option.days) === event.target.value)?.days ?? null)}>
          {setting.choices.map((option) => (
            <option key={option.days} value={option.days}>
              {option.label}{option.is_default ? " (default)" : ""}
            </option>
          ))}
        </select>
      </div>
      {save.error && <ErrorText>{save.error.message}</ErrorText>}
      <div className="flex justify-end gap-2">
        <Button type="button" size="sm" variant="outline" onClick={onClose}>Cancel</Button>
        <Button type="submit" size="sm" disabled={save.isPending}>Save</Button>
      </div>
    </form>
  );
}
