/** Needs attention's shared summary (#750): old link keys resolve through the
 * server's `legacy_keys`, and every successful write refreshes the count. */
import { screen, waitFor } from "@testing-library/react";
import { useMutation } from "@tanstack/react-query";
import { describe, expect, it } from "vitest";
import { apiMock, mockApi, ok } from "../test/api";
import { attentionSummaryOut } from "../test/fixtures";
import { renderWithProviders } from "../test/render";
import { attentionPath, levelCount, resolveType, useAttentionFollowsMutations, useAttentionSummary } from "./attention";

describe("resolveType", () => {
  const summary = attentionSummaryOut();
  it.each([
    ["payment_variations", "payment_variations"],
    ["match", "payment_variations"],
    ["price_change", "payment_variations"],
    ["auto_confirmed", "confirmed_automatically"],
    ["trade_rule", "category_rules"],
  ])("%s opens %s", (key, type) => {
    expect(resolveType(summary, key)?.key).toBe(type);
  });
  it("knows nothing of a key no type claims", () => {
    expect(resolveType(summary, "nonsense")).toBeUndefined();
    // An old review link without an account opens the whole page (#750).
    expect(resolveType(summary, "review")).toBeUndefined();
    expect(resolveType(summary, null)).toBeUndefined();
    expect(resolveType(undefined, "match")).toBeUndefined();
  });
});

describe("attention helpers", () => {
  it("builds page links and counted words", () => {
    expect(attentionPath()).toBe("/needs-attention");
    expect(attentionPath("late_bills", "t-1")).toBe("/needs-attention?type=late_bills&card=t-1");
    expect(levelCount({ key: "problem", title: "Problems", help: "", count: 1, counted: 1 })).toBe("1 problem");
    expect(levelCount({ key: "decide", title: "To decide", help: "", count: 5, counted: 5 })).toBe("5 to decide");
  });
});

function Probe({ fails = false }: { fails?: boolean }) {
  useAttentionFollowsMutations();
  const summary = useAttentionSummary();
  const write = useMutation({
    mutationFn: async () => {
      if (fails) throw new Error("refused");
    },
  });
  return (
    <>
      <output>{summary.data?.counted ?? "…"}</output>
      <button onClick={() => write.mutate()}>Write</button>
    </>
  );
}

const reads = () => apiMock.GET.mock.calls.filter(([path]) => path === "/attention/summary").length;

describe("useAttentionFollowsMutations", () => {
  it("refreshes the summary after a successful write", async () => {
    let late = 2;
    mockApi({ "GET /attention/summary": () => ok(attentionSummaryOut({ counts: { late_bills: late } })) });
    const { user } = renderWithProviders(<Probe />);
    expect(await screen.findByText("2")).toBeInTheDocument();
    late = 1;
    await user.click(screen.getByRole("button", { name: "Write" }));
    expect(await screen.findByText("1")).toBeInTheDocument();
    expect(reads()).toBe(2);
  });

  it("leaves it alone after a failed one", async () => {
    mockApi({ "GET /attention/summary": ok(attentionSummaryOut({ counts: { late_bills: 2 } })) });
    const { user } = renderWithProviders(<Probe fails />);
    expect(await screen.findByText("2")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Write" }));
    await waitFor(() => expect(reads()).toBe(1));
  });
});
