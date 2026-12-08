/* "Link these automatically from now on" (#1228, decision 241).
 *
 * Every action that links two existing rows — Link as transfer (the
 * register, an inbox card, Needs attention), "Transfer to" when it pairs
 * with an existing row, the split entry's "Match to the split entry" and a
 * merge of split entries — shows this before the link is made. It asks the
 * server (POST /matching/link-preview, read only) what rule the link would
 * make: a sentence, whether the pattern repeats (the checkbox's default, with
 * why) and N, the earlier pairs "Also link the N earlier ones" would link
 * now. The preview is fetched only when this panel opens: a person who asked
 * to link (never for every card or row on a page).
 *
 * The caller makes the link with the flags `onLink` hands it
 * (`create_rule`, `link_earlier`, `confirm_links`); its answer may name the
 * new rule, which "Adjust..." then opens in Settings -> Rules. */

import { useQuery } from "@tanstack/react-query";
import { useId, useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import type { components } from "../api/schema";
import { api, errorDetail } from "../lib/api";
import { formatDate } from "../lib/dates";
import { Button, ErrorText } from "./ui";

export type LinkPreview = components["schemas"]["LinkPreviewOut"];

/** What a link call takes to make its rule. */
export type LinkFlags = {
  create_rule: boolean;
  link_earlier: boolean;
  confirm_links: number | null;
};

export const NO_RULE: LinkFlags = { create_rule: false, link_earlier: false, confirm_links: null };

/** POST /matching/link-preview for these rows; `counts` asks a rule of the
 * whole pair (no payee) for its counts too. */
export function useLinkPreview(ids: string[], counts = false, enabled = true) {
  return useQuery({
    enabled,
    queryKey: ["link-preview", [...ids].sort(), counts],
    queryFn: async () => {
      const { data, error } = await api.POST("/matching/link-preview", {
        body: { transaction_ids: ids, counts },
      });
      if (error) throw new Error(errorDetail(error));
      return data as LinkPreview;
    },
  });
}

const plural = (n: number, one: string, many: string) => `${n} ${n === 1 ? one : many}`;

/** Why the box is checked, in words. */
export function repeatReason(preview: LinkPreview): string | null {
  const { linked_before, would_link } = preview.reason;
  const parts: string[] = [];
  if (linked_before > 0) parts.push(`You've linked this ${plural(linked_before + 1, "time", "times")}`);
  if (would_link > 0) parts.push(`it would link ${plural(would_link, "more pair", "more pairs")} now`);
  if (!parts.length) return null;
  const text = parts.join("; ");
  return text.charAt(0).toUpperCase() + text.slice(1) + ".";
}

/** The link's options and its button. `onLink` makes the link with the
 * flags chosen and resolves with the new rule's id, if one was made. */
export function LinkRuleOptions({
  ids,
  label,
  busy,
  onLink,
  onCancel,
}: {
  ids: string[];
  label: string;
  busy: boolean;
  onLink: (flags: LinkFlags) => Promise<string | null | undefined>;
  onCancel?: () => void;
}) {
  const navigate = useNavigate();
  const boxId = useId();
  const earlierId = useId();
  const preview = useLinkPreview(ids);
  const [checked, setChecked] = useState<boolean | null>(null);
  const [earlier, setEarlier] = useState(false);
  const data = preview.data;
  // A rule of the whole pair is counted only once its box is ticked.
  const wholePair = !!data?.rule && data.earlier === null;
  const on = checked ?? data?.repeats ?? false;
  const counted = useLinkPreview(ids, true, wholePair && on);
  const counts = wholePair ? (on ? counted.data : undefined) : data;
  // N: every pair the rule would link now with no start, later ones
  // included; the opt-in names only the ones before the pair, and confirms N.
  const n = counts?.earlier ?? 0;
  const later = counts?.later ?? 0;
  const before = Math.max(n - later, 0);

  const flags = (): LinkFlags => ({
    create_rule: on,
    link_earlier: on && earlier && before > 0,
    confirm_links: on && earlier && before > 0 ? n : null,
  });

  const adjust = async () => {
    // The link's own error shows where the caller shows it.
    const ruleId = await onLink({ ...flags(), create_rule: true }).catch(() => null);
    if (ruleId) navigate(`/settings/rules?rule=${ruleId}`);
  };

  return (
    <div className="space-y-2 text-sm" role="group" aria-label={label}>
      {preview.isPending && (
        <p role="status" className="text-xs text-muted-foreground">
          Checking whether this repeats…
        </p>
      )}
      {preview.error && <ErrorText>{`Could not draft a rule: ${preview.error.message}`}</ErrorText>}
      {data?.covered_by && (
        <p className="text-xs text-muted-foreground">
          {data.covered_by.state === "active"
            ? "A rule already links these (its window may differ): "
            : `A ${data.covered_by.state === "disabled" ? "paused" : "draft"} rule covers these: `}
          {data.covered_by.sentence}.{" "}
          <Link className="underline" to={`/settings/rules?rule=${data.covered_by.id}`}>
            {data.covered_by.state === "active" ? "Edit" : "Edit or resume"}
          </Link>
        </p>
      )}
      {data?.rule && !data.covered_by && (
        <div className="space-y-1 rounded-md border border-border p-2 text-xs">
          <label htmlFor={boxId} className="flex items-start gap-2">
            <input
              id={boxId}
              type="checkbox"
              className="mt-0.5"
              checked={on}
              onChange={(e) => setChecked(e.target.checked)}
            />
            <span>
              <span className="font-medium">Link these automatically from now on</span>
              <span className="block text-muted-foreground">
                {data.rule.sentence}
                {data.start ? ` (from ${formatDate(data.start)})` : ""}.
              </span>
              {data.repeats && repeatReason(data) && (
                <span className="block text-muted-foreground">{repeatReason(data)}</span>
              )}
              {on && later > 0 && (
                <span className="block text-muted-foreground">
                  It also covers {plural(later, "later pair", "later pairs")},{" "}
                  {data.automatic
                    ? "which the next sync links."
                    : "which are offered to you as cards (your matching option is Recommend)."}
                </span>
              )}
            </span>
          </label>
          {on && before > 0 && (
            <label htmlFor={earlierId} className="ml-5 flex items-center gap-2">
              <input
                id={earlierId}
                type="checkbox"
                checked={earlier}
                onChange={(e) => setEarlier(e.target.checked)}
              />
              <span>
                Also link the {plural(before, "earlier one", "earlier ones")}
                {later > 0 ? ` (and the ${plural(later, "later one", "later ones")})` : ""} now
              </span>
            </label>
          )}
          <button type="button" className="ml-5 underline" disabled={busy} onClick={() => void adjust()}>
            Adjust…
          </button>
        </div>
      )}
      <div className="flex flex-wrap gap-2">
        <Button size="sm" disabled={busy || preview.isPending} onClick={() => void onLink(flags()).catch(() => null)}>
          {label}
        </Button>
        {onCancel && (
          <Button size="sm" variant="ghost" onClick={onCancel}>
            Cancel
          </Button>
        )}
      </div>
    </div>
  );
}
