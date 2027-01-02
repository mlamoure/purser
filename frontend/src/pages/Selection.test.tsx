import { screen, waitFor } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { apiMock, fail, mockApi, ok } from "../test/api";
import { categorizeStatus } from "../test/fixtures";
import { renderWithProviders } from "../test/render";
import Selection from "./Selection";

const ROW = {
  id: "11111111-1111-4111-8111-111111111111",
  date: "2026-10-20",
  payee: "Example Bakery",
  description: "SYNTHETIC CARD 1111",
  status: "posted",
  origin: "import",
  amount: "-12.50",
  account_path: "assets.checking",
  category_path: "expenses.dining",
};

describe("Selection (#437 present)", () => {
  it("loads the presented rows by id and shows the agent's note", async () => {
    mockApi({ "GET /transactions/selection": ok([ROW]) });
    renderWithProviders(<Selection />, {
      route: `/selection?id=${ROW.id}&note=largest+this+week`,
    });
    expect(await screen.findByText("Example Bakery")).toBeInTheDocument();
    expect(screen.getByText("largest this week")).toBeInTheDocument();
    expect(screen.getByText("-$12.50")).toBeInTheDocument();
    expect(apiMock.GET).toHaveBeenCalledWith("/transactions/selection", {
      params: { query: { id: [ROW.id], register_view: "annotated" } },
    });
  });

  it("says so when the link names nothing", () => {
    mockApi({});
    renderWithProviders(<Selection />, { route: "/selection" });
    expect(screen.getByText("This link names no transactions.")).toBeInTheDocument();
  });
});

describe("Selection: Send to AI for categorization (#776, #1046)", () => {
  const OTHER = {
    ...ROW,
    id: "22222222-2222-4222-8222-222222222222",
    payee: "Example Grocer",
    status: "pending",
    category_path: "expenses.uncategorized",
  };
  const REPLACEMENT = "33333333-3333-4333-8333-333333333333";
  const configured = () =>
    mockApi({ "GET /categorize/status": ok(categorizeStatus({ provider: "local", configured: true })) });
  const route = `/selection?id=${ROW.id}&id=${OTHER.id}&note=check+these`;

  it("is not offered while AI categorization is off", async () => {
    mockApi({ "GET /transactions/selection": ok([ROW, OTHER]) });
    renderWithProviders(<Selection />, { route });
    expect(await screen.findByText("Example Bakery")).toBeInTheDocument();
    await waitFor(() => expect(apiMock.GET).toHaveBeenCalledWith("/categorize/status"));
    expect(screen.queryByRole("button", { name: "Send to AI for categorization" })).not.toBeInTheDocument();
  });

  it("asks about every selected row, shows each answer and follows a replaced row", async () => {
    configured();
    mockApi({
      // After the ask, the posted row is its replacement and the pending one
      // carries its new category.
      "GET /transactions/selection": (init) =>
        ok(
          (init.params?.query?.id as string[]).map((id) =>
            id === REPLACEMENT
              ? { ...ROW, id: REPLACEMENT, category_path: "expenses.groceries" }
              : id === ROW.id
                ? ROW
                : OTHER,
          ),
        ),
      "POST /categorize/ask": ok({
        provider: "local",
        model: "example-model",
        dry_run: false,
        asked: 2,
        counts: { changed: 1, below_confidence: 1, unchanged: 0 },
        results: [
          {
            transaction_id: ROW.id,
            outcome: "changed",
            old_category: "expenses.dining",
            new_category: "expenses.groceries",
            confidence: 0.9,
            current_id: REPLACEMENT,
          },
          {
            transaction_id: OTHER.id,
            outcome: "below_confidence",
            category: "expenses.uncategorized",
            suggested_category: "expenses.dining",
            confidence: 0.4,
            threshold: 0.7,
          },
        ],
      }),
    });
    const { user } = renderWithProviders(<Selection />, { route });

    await screen.findByText("Example Bakery");
    await user.click(await screen.findByRole("button", { name: "Send to AI for categorization" }));

    expect(apiMock.POST).toHaveBeenCalledWith("/categorize/ask", {
      body: { transaction_ids: [ROW.id, OTHER.id], dry_run: false },
    });
    expect(await screen.findByRole("status")).toHaveTextContent(
      "Asked the AI about 2 transactions: 1 changed, 1 not sure enough.",
    );
    expect(
      await screen.findByText("AI chose expenses.groceries (90% sure). It was expenses.dining."),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        "AI suggested expenses.dining but was 40% sure and needs 70%. Nothing changed.",
      ),
    ).toBeInTheDocument();
    // The selection now names the replacement, and the agent's note is kept.
    await waitFor(() =>
      expect(apiMock.GET).toHaveBeenCalledWith("/transactions/selection", {
        params: { query: { id: [REPLACEMENT, OTHER.id], register_view: "annotated" } },
      }),
    );
    expect(screen.getByText("check these")).toBeInTheDocument();
  });

  it("says when the provider failed, and shows a refusal", async () => {
    configured();
    mockApi({
      "GET /transactions/selection": ok([ROW, OTHER]),
      "POST /categorize/ask": ok({
        provider: "local",
        model: "example-model",
        dry_run: false,
        asked: 0,
        counts: { not_asked: 2 },
        provider_error: "provider returned HTTP 500",
        results: [
          { transaction_id: ROW.id, outcome: "not_asked", reason: "the provider failed: provider returned HTTP 500" },
          { transaction_id: OTHER.id, outcome: "not_asked", reason: "the provider failed before this one was sent" },
        ],
      }),
    });
    const { user } = renderWithProviders(<Selection />, { route });
    await screen.findByText("Example Bakery");
    await user.click(await screen.findByRole("button", { name: "Send to AI for categorization" }));
    expect(await screen.findByRole("status")).toHaveTextContent(
      "Asked the AI about 0 transactions: 2 not asked. The provider failed (provider returned HTTP 500).",
    );

    mockApi({ "POST /categorize/ask": fail(422, "AI categorization has a provider but no model.") });
    await user.click(screen.getByRole("button", { name: "Send to AI for categorization" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("a provider but no model");
  });
});
