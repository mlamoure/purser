import { useState } from "react";
import { useMutation } from "@tanstack/react-query";
import type { components } from "../../api/schema";
import { api, errorDetail } from "../../lib/api";
import { formatDate } from "../../lib/dates";
import { formatMoney, moneyEditText } from "../../lib/money";
import { usePathNames } from "../../lib/names";
import CategorySelect from "../CategorySelect";
import { PayeeInput } from "../PayeeInput";
import { sameTags, tagIds, type TagBrief } from "../../lib/tags";
import { TagsField } from "../TagsField";
import { Button, ErrorText, Input } from "../ui";

type Edit = components["schemas"]["HistoricalEditIn"];
type Preview = components["schemas"]["HistoricalEditPreview"];
export type EditReceipt = components["schemas"]["HistoricalEditResult"];
type Transaction = components["schemas"]["TransactionOut"];

class StaleEdit extends Error {}

function editError(error: unknown, response: Response): Error {
  return response.status === 409 ? new StaleEdit(errorDetail(error)) : new Error(errorDetail(error));
}

export function EditFailure({ error, onReload }: { error: Error; onReload: () => void }) {
  return <div>
    <ErrorText>{error.message}</ErrorText>
    {error instanceof StaleEdit && (
      <Button size="sm" variant="outline" onClick={onReload} type="button">Close and reload register</Button>
    )}
  </div>;
}

export async function previewEdit(txId: string, body: Edit) {
  const { data, error, response } = await api.POST("/transactions/{tx_id}/edit-preview", {
    params: { path: { tx_id: txId } }, body,
  });
  if (error) throw editError(error, response);
  return data;
}

/** Purser also serves the register over LAN HTTP, where randomUUID is unavailable. */
function newRetryKey(): string {
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  bytes[6] = (bytes[6] & 0x0f) | 0x40;
  bytes[8] = (bytes[8] & 0x3f) | 0x80;
  const hex = Array.from(bytes, (byte) => byte.toString(16).padStart(2, "0")).join("");
  return [hex.slice(0, 8), hex.slice(8, 12), hex.slice(12, 16), hex.slice(16, 20), hex.slice(20)].join("-");
}

/** Display all significant decimal places when a correction is smaller than a cent. */
function exactMoney(amount: string, currency: string, signed = false): string {
  const fraction = amount.split(".")[1]?.replace(/0+$/, "") ?? "";
  return formatMoney(amount, { currency, places: Math.max(2, fraction.length), signDisplay: signed ? "always" : "auto" });
}

/** What a person puts beside a row: each only when it changed. */
type Notes = { memo?: string; tags?: readonly TagBrief[] };

/** Save a row's memo (decision 413) and tags (decision 510): annotations, no
 * correction. */
async function saveNotes(txId: string, { memo, tags }: Notes) {
  const params = { path: { tx_id: txId } };
  if (memo !== undefined) {
    const { error } = await api.PUT("/transactions/{tx_id}/memo", { params, body: { memo: memo.trim() || null } });
    if (error) throw new Error(errorDetail(error));
  }
  if (tags !== undefined) {
    const { error } = await api.PUT("/transactions/{tx_id}/tags", { params, body: { tags: tagIds(tags) } });
    if (error) throw new Error(errorDetail(error));
  }
}

export function EditReview({ txId, body, preview, notes = {}, onBack, onDone, onReload }: {
  txId: string;
  body: Edit;
  preview: Preview;
  /** A changed memo and changed tags, saved once the correction is applied. */
  notes?: Notes;
  onBack: () => void;
  onReload: () => void;
  onDone: (receipt: EditReceipt) => void;
}) {
  const pathName = usePathNames();
  const [retryKey] = useState(newRetryKey);
  const breaksMatch = preview.remove_matches.length > 0;
  const apply = useMutation({
    mutationFn: async () => {
      const { data, error, response } = await api.POST("/transactions/{tx_id}/edit-apply", {
        params: { path: { tx_id: txId } },
        body: { ...body, preview_token: preview.preview_token, retry_key: retryKey, remove_matches: breaksMatch },
      });
      if (error) throw editError(error, response);
      await saveNotes(data.transaction_id, notes);
      return data;
    },
    onSuccess: onDone,
  });
  return (
    <section aria-label="Review transaction edit" className="space-y-2 rounded-md border p-3 text-sm">
      {breaksMatch && <p>Saving this edit will remove the following matches.</p>}
      {preview.remove_matches.map((match) => (
        <div key={match.id}>
          <strong>{match.kind.replaceAll("_", " ")}</strong>
          <ul className="list-disc pl-5">
            {match.transaction_ids.map((id) => {
              const row = preview.affected.find((r) => r.transaction_id === id);
              return <li key={id}>{row ? (
                <>{formatDate(row.date)} · {row.description || row.payee || id}
                  <ul>{row.postings.map((p, i) =>
                    <li key={i}>{pathName(p.account)} {exactMoney(p.amount, p.currency)}</li>,
                  )}</ul>
                </>
              ) : id}</li>;
            })}
          </ul>
        </div>
      ))}
      <h4 className="font-medium">Account balance changes</h4>
      {preview.deltas.length ? <ul>{preview.deltas.map((p) =>
        <li key={p.account + p.currency}>{pathName(p.account)} {exactMoney(p.amount, p.currency, true)}</li>,
      )}</ul> : <p>Balances stay the same.</p>}
      {apply.error && <EditFailure error={apply.error} onReload={onReload} />}
      <div className="flex gap-2">
        <Button size="sm" disabled={apply.isPending} onClick={() => apply.mutate()}>
          {breaksMatch ? "Remove match and save edit" : "Save edit"}
        </Button>
        <Button size="sm" variant="outline" disabled={apply.isPending} onClick={onBack}>Back to edit</Button>
      </div>
    </section>
  );
}

/** Edit a posted row (#1172): its ledger fields go through a reviewed
 * correction; its memo (decision 413) and its tags (decision 510) are
 * annotations, saved on their own with no correction and no review. */
export function EditPosted({ t, accountPath, initialCategory, onDone, onNotesSaved, onCancel, onReload }: {
  t: Transaction; accountPath: string; initialCategory?: string; onDone: (receipt: EditReceipt) => void;
  onNotesSaved: () => void; onCancel: () => void; onReload: () => void;
}) {
  const original = { amount: moneyEditText(t.amount ?? ""), date: t.date, payee: t.payee ?? "" };
  const [memo, setMemo] = useState(t.memo ?? "");
  const [tags, setTags] = useState<readonly TagBrief[]>(t.tags ?? []);
  const notes: Notes = {
    ...(memo.trim() !== (t.memo ?? "") ? { memo } : {}),
    ...(!sameTags(tags, t.tags ?? []) ? { tags } : {}),
  };
  const notesChanged = Object.keys(notes).length > 0;
  const originalCategory = t.is_transfer && t.transfer_account_path ? `[${t.transfer_account_path}]` : (t.category_path ?? "");
  const [category, setCategory] = useState(initialCategory ?? originalCategory);
  const [draft, setDraft] = useState(original);
  const body: Edit = { account: t.split_account_path ?? accountPath };
  if (category !== originalCategory) body.category = category;
  if (draft.date !== original.date) body.date = draft.date;
  if (draft.payee !== original.payee) body.payee = draft.payee;
  if (draft.amount !== original.amount) body.amount = draft.amount;
  const ledgerChanged = Object.keys(body).length > 1;
  const review = useMutation({
    mutationFn: async (edit: Edit) => {
      // With a ledger change the memo and the tags are saved when the reviewed edit is applied.
      if (ledgerChanged) return { body: edit, preview: await previewEdit(t.id, edit) };
      await saveNotes(t.id, notes);
      return null;
    },
    onSuccess: (reviewed) => {
      if (!reviewed) onNotesSaved();
    },
  });
  if (review.data) return (
    <EditReview txId={t.id} {...review.data} notes={notes}
      onBack={review.reset} onDone={onDone} onReload={onReload} />
  );
  return (
    <form className="space-y-2 text-sm" onSubmit={(e) => { e.preventDefault(); review.mutate(body); }}>
      <fieldset disabled={review.isPending} className="flex flex-wrap gap-3">
        <legend className="mb-2 font-medium">Edit transaction</legend>
        <label>Date<Input type="date" required value={draft.date} onChange={(e) => setDraft({ ...draft, date: e.target.value })} /></label>
        {!t.split_lines && <label>Amount<Input required inputMode="decimal" value={draft.amount} onChange={(e) => setDraft({ ...draft, amount: e.target.value })} /></label>}
        {!t.split_lines && <label>Category or transfer account
          <CategorySelect value={category} currentAccountPath={accountPath} includeClosed
            aria-label="Edited category or transfer account" onChange={setCategory} />
        </label>}
        <label>Payee<PayeeInput account={t.split_account_path ?? accountPath} value={draft.payee} onChange={(payee) => setDraft({ ...draft, payee })} /></label>
        <label>Memo<Input maxLength={500} value={memo} onChange={(e) => setMemo(e.target.value)} /></label>
        <TagsField label="Tags" className="w-72 gap-0 [&>label]:text-sm [&>label]:text-foreground" value={tags} onChange={setTags} />
      </fieldset>
      {review.error && <EditFailure error={review.error} onReload={onReload} />}
      <Button size="sm" type="submit" disabled={review.isPending || (!ledgerChanged && !notesChanged)}>
        {ledgerChanged ? "Review edit" : "Save"}
      </Button>
      <Button size="sm" variant="ghost" type="button" disabled={review.isPending} onClick={onCancel}>Cancel</Button>
    </form>
  );
}
