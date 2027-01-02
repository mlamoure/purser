import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import type { components } from "../../api/schema";
import { QueryState } from "../../components/QueryState";
import { Button, Card, ErrorText, Input, Label } from "../../components/ui";
import { api, errorDetail } from "../../lib/api";

type Payee = components["schemas"]["ManagedPayeeOut"];

export default function Payees() {
  const [text, setText] = useState("");
  const [q, setQuery] = useState("");
  const [selection, select] = useState<Payee | null>(null);
  const [name, setName] = useState("");
  const [saved, setSaved] = useState("");
  const qc = useQueryClient();
  const items = useQuery({
    queryKey: ["managed-payees", q],
    queryFn: async () => {
      const { data, error } = await api.GET("/payees/manage", { params: { query: { q } } });
      if (error) throw new Error(errorDetail(error));
      return data ?? [];
    },
  });
  const save = useMutation({
    mutationFn: async ({ item, payee }: { item: Payee; payee: string | null }) => {
      const { data, error } = await api.PATCH("/payees/{payee_id}/display-name", {
        params: { path: { payee_id: item.id } },
        body: { expected: item.payee, payee },
      });
      if (error || !data) throw new Error(errorDetail(error));
      return data;
    },
    onSuccess: (item) => {
      select(null);
      setSaved(`Payee displayed as ${item.payee}.`);
      void qc.invalidateQueries({ queryKey: ["managed-payees"] });
    },
  });

  return (
    <div className="space-y-4">
      <form className="flex items-end gap-2" onSubmit={(event) => {
        event.preventDefault();
        setQuery(text.trim());
      }}>
        <div className="flex-1 space-y-1">
          <Label htmlFor="payee-search">Find a payee</Label>
          <Input id="payee-search" value={text} maxLength={200} onChange={(event) => setText(event.target.value)} />
        </div>
        <Button type="submit" variant="outline">Search</Button>
      </form>
      {saved && <p role="status">{saved}</p>}
      {selection && (
        <Card>
          <form className="space-y-3" onSubmit={(event) => {
            event.preventDefault();
            if (name.trim() && name.trim() !== selection.payee) {
              save.mutate({ item: selection, payee: name.trim() });
            }
          }}>
            <p>
              This changes how {selection.payee} is shown on past and future transactions and schedules,
              including its aliases. Bank text and transaction history are kept.
            </p>
            <div className="space-y-1">
              <Label htmlFor="display-name">Display name</Label>
              <Input id="display-name" value={name} maxLength={200} onChange={(event) => setName(event.target.value)} autoFocus />
            </div>
            {save.error && <ErrorText>{save.error.message}</ErrorText>}
            <div className="flex flex-wrap gap-2">
              <Button type="submit" disabled={save.isPending || !name.trim() || name.trim() === selection.payee}>Save display name</Button>
              {selection.corrected && (
                <Button type="button" variant="outline" disabled={save.isPending}
                  onClick={() => save.mutate({ item: selection, payee: null })}>Restore original name</Button>
              )}
              <Button type="button" variant="ghost" disabled={save.isPending} onClick={() => select(null)}>Cancel</Button>
            </div>
          </form>
        </Card>
      )}
      <QueryState query={items} what="payees" empty="No matching payees.">
        {(list) => (
          <ul className="divide-y divide-border">
            {list.map((item) => (
              <li key={item.id} className="flex items-center justify-between gap-3 py-2">
                <div>
                  <div>{item.payee}</div>
                  {item.aliases > 0 && <div className="text-sm text-muted-foreground">
                    {item.aliases} {item.aliases === 1 ? "alias" : "aliases"}
                  </div>}
                </div>
                <Button variant="outline" size="sm" disabled={save.isPending}
                  aria-label={`Edit display name for ${item.payee}`}
                  onClick={() => { save.reset(); setSaved(""); select(item); setName(item.payee); }}>Edit display name</Button>
              </li>
            ))}
          </ul>
        )}
      </QueryState>
    </div>
  );
}
