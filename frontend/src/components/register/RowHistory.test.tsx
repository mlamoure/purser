import { act, fireEvent, screen, waitFor, within } from "@testing-library/react";
import axe from "axe-core";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { apiMock, fail, mockApi, ok, type CallInit, type Route } from "../../test/api";
import { renderWithProviders } from "../../test/render";
import type { HistoryActor, HistoryChange, TransactionHistory } from "../../lib/transactionHistory";
import { HOVER_CLOSE_MS, HOVER_OPEN_MS, RowHistoryButton } from "./RowHistory";

const HISTORY = "GET /transactions/{transaction_id}/history";
const BUTTON = "History of Corner Grocer, Nov 12, 2026";

const you: HistoryActor = { kind: "person", is_you: true, user: { id: "u-1", name: "owner@example.com", is_you: true }, token: null };
const myAgent: HistoryActor = {
  kind: "api_token",
  is_you: false,
  user: { id: "u-1", name: "owner@example.com", is_you: true },
  token: { id: "k-1", name: "my-agent", revoked_at: null },
};
const purser: HistoryActor = { kind: "purser", is_you: false, user: null, token: null };

const change = (over: Partial<HistoryChange> = {}): HistoryChange => ({
  revision_id: null,
  reversal_revision_id: null,
  at: "2026-11-28T21:14:00Z",
  action: "category_changed",
  label: "Category changed",
  detail: "Shopping → Dining",
  category_source: null,
  actor: myAgent,
  channel: "mcp",
  request_id: "req-1",
  ...over,
});

const history = (over: Partial<TransactionHistory> = {}): TransactionHistory => ({
  original_revision_id: null,
  transaction_id: "tx-1",
  created: {
    at: "2026-11-27T06:45:00Z",
    source: "bank_feed",
    actor: null,
    channel: null,
    feed: { provider: "simplefin", connection: "Example Bank", synced_at: "2026-11-27T06:45:00Z" },
    file: null,
    purser: null,
  },
  changes: [
    change(),
    change({
      at: "2026-11-27T06:45:00Z",
      action: "category_set",
      label: "Category set by a rule",
      detail: "Shopping",
      category_source: "rule",
      actor: purser,
      channel: null,
      request_id: null,
    }),
  ],
  next_cursor: null,
  retention_days: 90,
  may_be_incomplete: false,
  can_open_audit_log: true,
  ...over,
});

const t = { id: "tx-1", payee: "Corner Grocer", description: "CHECKCARD 1112 CORNER GROCER", date: "2026-11-12" };

function renderButton(route: Route = ok(history())) {
  mockApi({ [HISTORY]: route });
  return renderWithProviders(
    <div>
      <button type="button">Before</button>
      <RowHistoryButton t={t} />
      <button type="button">After</button>
    </div>,
  );
}

const historyCalls = () => apiMock.GET.mock.calls.filter(([path]) => path === "/transactions/{transaction_id}/history");

afterEach(() => {
  vi.useRealTimers();
});

describe("RowHistoryButton (#981)", () => {
  it("opens pinned on click, loads once, moves focus in, and Escape closes it back to the button", async () => {
    const { user } = renderButton();
    const button = screen.getByRole("button", { name: BUTTON });
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(historyCalls()).toHaveLength(0);

    await user.click(button);
    const dialog = await screen.findByRole("dialog", { name: "History" });
    expect(button).toHaveAttribute("aria-expanded", "true");
    expect(await within(dialog).findByText("From the bank feed")).toBeInTheDocument();
    expect(historyCalls()).toEqual([
      ["/transactions/{transaction_id}/history", { params: { path: { transaction_id: "tx-1" }, query: {} } }],
    ]);
    expect(within(dialog).getByRole("button", { name: "Close history" })).toHaveFocus();

    await user.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    expect(button).toHaveFocus();
    expect(historyCalls()).toHaveLength(1);
  });

  it("says who put a tag on and who took one off (#1728)", async () => {
    const { user } = renderButton(
      ok(
        history({
          changes: [
            change({ action: "edited", label: "Tag removed", detail: "Gift", actor: you }),
            change({ action: "edited", label: "Tag added", detail: "Maine 2026", actor: myAgent }),
          ],
        }),
      ),
    );
    await user.click(screen.getByRole("button", { name: BUTTON }));
    const entry = async (text: string) => (await screen.findByText(text)).closest("li");
    expect(await entry("Tag removed")).toHaveTextContent(/Gift.*You/);
    expect(await entry("Tag added")).toHaveTextContent(/Maine 2026.*my-agent/);
  });

  it("opens pinned with Enter or Space, and the button or × closes it", async () => {
    const { user } = renderButton();
    const button = screen.getByRole("button", { name: BUTTON });
    button.focus();
    await user.keyboard("{Enter}");
    expect(await screen.findByRole("dialog", { name: "History" })).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Close history" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    expect(button).toHaveFocus();

    await user.keyboard(" ");
    expect(await screen.findByRole("dialog", { name: "History" })).toBeInTheDocument();
    await user.click(button);
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
  });

  it("closes on a click outside", async () => {
    const { user } = renderButton();
    await user.click(screen.getByRole("button", { name: BUTTON }));
    await screen.findByRole("dialog", { name: "History" });
    await user.click(screen.getByRole("button", { name: "Before" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    // Focus stays where the person clicked.
    expect(screen.getByRole("button", { name: "Before" })).toHaveFocus();
  });

  it("does not open when tabbing past the button", async () => {
    const { user } = renderButton();
    screen.getByRole("button", { name: "Before" }).focus();
    await user.tab();
    expect(screen.getByRole("button", { name: BUTTON })).toHaveFocus();
    await user.tab();
    expect(screen.getByRole("button", { name: "After" })).toHaveFocus();
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(historyCalls()).toHaveLength(0);
  });

  it("opens a preview after resting the pointer 300 ms, stays open in the popover, and closes 200 ms after leaving both", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    renderButton();
    const button = screen.getByRole("button", { name: BUTTON });
    const mouse = { pointerType: "mouse" };

    fireEvent.pointerEnter(button, mouse);
    act(() => vi.advanceTimersByTime(HOVER_OPEN_MS - 1));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    act(() => vi.advanceTimersByTime(1));
    const dialog = await screen.findByRole("dialog", { name: "History" });
    // A preview takes no focus.
    expect(dialog).not.toContainElement(document.activeElement as HTMLElement);

    // Into the popover: it stays open.
    fireEvent.pointerLeave(button, mouse);
    fireEvent.pointerEnter(dialog, mouse);
    act(() => vi.advanceTimersByTime(HOVER_CLOSE_MS * 2));
    expect(screen.getByRole("dialog")).toBeInTheDocument();

    fireEvent.pointerLeave(dialog, mouse);
    act(() => vi.advanceTimersByTime(HOVER_CLOSE_MS - 1));
    expect(screen.getByRole("dialog")).toBeInTheDocument();
    act(() => vi.advanceTimersByTime(1));
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    expect(button).not.toHaveFocus();
    expect(historyCalls()).toHaveLength(1);
  });

  it("does not open a preview when the pointer leaves before 300 ms, nor on a touch", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    renderButton();
    const button = screen.getByRole("button", { name: BUTTON });
    fireEvent.pointerEnter(button, { pointerType: "mouse" });
    act(() => vi.advanceTimersByTime(HOVER_OPEN_MS - 50));
    fireEvent.pointerLeave(button, { pointerType: "mouse" });
    act(() => vi.advanceTimersByTime(HOVER_OPEN_MS));
    fireEvent.pointerEnter(button, { pointerType: "touch" });
    act(() => vi.advanceTimersByTime(HOVER_OPEN_MS * 2));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(historyCalls()).toHaveLength(0);
  });

  it("pins a preview that is clicked, moving focus into it and back to the button on Escape", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    renderButton();
    // Real pointer events (a press on the button is pointerdown, then
    // click): Radix takes that press for one outside the popover.
    const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
    const button = screen.getByRole("button", { name: BUTTON });
    await user.hover(button);
    act(() => vi.advanceTimersByTime(HOVER_OPEN_MS));
    await screen.findByRole("dialog", { name: "History" });
    await user.click(button);
    await waitFor(() => expect(screen.getByRole("button", { name: "Close history" })).toHaveFocus());
    // Pinned: leaving does not close it.
    await user.unhover(button);
    act(() => vi.advanceTimersByTime(HOVER_CLOSE_MS * 3));
    expect(screen.getByRole("dialog")).toBeInTheDocument();
    await user.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    expect(button).toHaveFocus();
  });

  it("makes one request per open", async () => {
    const { user } = renderButton();
    const button = screen.getByRole("button", { name: BUTTON });
    await user.click(button);
    await screen.findByText("From the bank feed");
    await user.click(button);
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    await user.click(button);
    await screen.findByText("From the bank feed");
    expect(historyCalls()).toHaveLength(2);
  });

  it("shows Created and the changes newest first, each with who, how and when", async () => {
    const { user } = renderButton();
    await user.click(screen.getByRole("button", { name: BUTTON }));
    const dialog = await screen.findByRole("dialog", { name: "History" });
    await within(dialog).findByText("From the bank feed");
    expect(dialog).toHaveTextContent("Example Bank · SimpleFIN");
    expect(dialog).toHaveTextContent("Synced Nov 27, 2026, 6:45 AM");
    const items = within(dialog).getAllByRole("listitem");
    expect(items.map((i) => i.textContent)).toEqual([
      "Category changed Shopping → Diningmy-agent · API token · via MCPNov 28, 2026, 9:14 PMAudit log ↗",
      "Category set by a rule ShoppingPurserNov 27, 2026, 6:45 AM",
    ]);
    // A token is named as a token, never as an agent.
    expect(dialog).not.toHaveTextContent(/(?<!my-)agent/i);
  });

  it("links a change to the Audit log only when the caller can open it and the change has a request", async () => {
    const { user, unmount } = renderButton();
    await user.click(screen.getByRole("button", { name: BUTTON }));
    const links = await screen.findAllByRole("link", { name: /Audit log/ });
    expect(links).toHaveLength(1);
    // The page opens a request link on every view over all time (#990).
    expect(links[0]).toHaveAttribute("href", "/settings/audit?request_id=req-1");
    unmount();

    const member = renderButton(ok(history({ can_open_audit_log: false })));
    await member.user.click(screen.getByRole("button", { name: BUTTON }));
    await screen.findByText("Category changed");
    expect(screen.queryByRole("link", { name: /Audit log/ })).not.toBeInTheDocument();
  });

  it("names each kind of creator from the response alone", async () => {
    const cases: [Partial<TransactionHistory["created"]>, string, string][] = [
      [{ source: "person", actor: you, channel: "ui" }, "You", "Signed in to the Purser UI"],
      [
        { source: "person", actor: { ...you, is_you: false, user: { id: "u-2", name: "alex@example.com", is_you: false } }, channel: "ui" },
        "alex@example.com",
        "Signed in to the Purser UI",
      ],
      [{ source: "person", actor: { ...you, is_you: false, user: null }, channel: "ui" }, "Another person", "Signed in"],
      [{ source: "api_token", actor: myAgent, channel: "mcp" }, "my-agent", "API token · via MCP"],
      [
        { source: "api_token", actor: { ...myAgent, user: { id: "u-2", name: "alex@example.com", is_you: false } }, channel: "mcp" },
        "my-agent (alex@example.com's)",
        "API token · via MCP",
      ],
      [
        {
          source: "api_token",
          actor: { ...myAgent, token: { id: "k-2", name: "budget-script", revoked_at: "2026-11-12T15:00:00Z" } },
          channel: "rest",
        },
        "budget-script",
        "API token, revoked Nov 12, 2026 · via the REST API",
      ],
      [
        { source: "api_token", actor: { ...myAgent, token: null, user: { id: "u-2", name: "alex@example.com", is_you: false } }, channel: "mcp" },
        "An API token of alex@example.com's",
        "via MCP",
      ],
      [{ source: "api_token", actor: { ...myAgent, token: null, user: null }, channel: "rest" }, "Another person's API token", "via the REST API"],
      [
        { source: "file_import", actor: you, file: { format: "quicken", imported_at: "2026-10-03T10:12:00Z" } },
        "From a file import",
        "Quicken · imported by You",
      ],
      [
        { source: "purser", purser: { kind: "reconciliation_adjustment", label: "Reconciliation adjustment" } },
        "Purser",
        "Reconciliation adjustment",
      ],
    ];
    for (const [created, who, how] of cases) {
      const base = history();
      const view = renderButton(ok({ ...base, created: { ...base.created, feed: null, ...created }, changes: [] }));
      await view.user.click(screen.getByRole("button", { name: BUTTON }));
      const dialog = await screen.findByRole("dialog", { name: "History" });
      expect(await within(dialog).findByText(who)).toBeInTheDocument();
      expect(dialog).toHaveTextContent(how);
      view.unmount();
    }
  });

  it("says when there are no changes, and when retention may have cut the list off", async () => {
    const none = renderButton(ok(history({ changes: [] })));
    await none.user.click(screen.getByRole("button", { name: BUTTON }));
    expect(await screen.findByText("No changes since it was created.")).toBeInTheDocument();
    expect(screen.queryByText(/Changes are kept for/)).not.toBeInTheDocument();
    none.unmount();

    const old = renderButton(ok(history({ changes: [], may_be_incomplete: true, retention_days: 30 })));
    await old.user.click(screen.getByRole("button", { name: BUTTON }));
    expect(await screen.findByText("No changes in the last 30 days.")).toBeInTheDocument();
    expect(screen.getByText("Changes are kept for 30 days. Older ones are not shown.")).toBeInTheDocument();
  });

  it("shows a skeleton while it loads, then the history", async () => {
    let answer: (r: { data: TransactionHistory }) => void = () => {};
    const { user } = renderButton(() => new Promise((resolve) => (answer = resolve)));
    await user.click(screen.getByRole("button", { name: BUTTON }));
    const dialog = await screen.findByRole("dialog", { name: "History" });
    expect(within(dialog).getByText("Loading…")).toBeInTheDocument();
    expect(dialog.querySelector("[aria-busy=true]")).not.toBeNull();
    act(() => answer({ data: history() }));
    expect(await within(dialog).findByText("From the bank feed")).toBeInTheDocument();
    expect(within(dialog).queryByText("Loading…")).not.toBeInTheDocument();
  });

  it("says when it did not load, and Try again asks again", async () => {
    let calls = 0;
    const { user } = renderButton(() => (++calls === 1 ? fail(500, "boom") : ok(history())));
    await user.click(screen.getByRole("button", { name: BUTTON }));
    expect(await screen.findByRole("alert")).toHaveTextContent("The history did not load.");
    await user.click(screen.getByRole("button", { name: "Try again" }));
    expect(await screen.findByText("From the bank feed")).toBeInTheDocument();
    expect(historyCalls()).toHaveLength(2);
  });

  it("loads older changes with the cursor on request", async () => {
    const older = change({ at: "2026-11-03T06:46:00Z", label: "Category set by AI", detail: "Shopping", actor: purser, channel: null, request_id: null });
    const { user } = renderButton((init: CallInit) =>
      init.params?.query?.cursor === "c-2"
        ? ok(history({ changes: [older], next_cursor: null }))
        : ok(history({ next_cursor: "c-2" })),
    );
    await user.click(screen.getByRole("button", { name: BUTTON }));
    const dialog = await screen.findByRole("dialog", { name: "History" });
    expect(await within(dialog).findAllByRole("listitem")).toHaveLength(2);
    await user.click(within(dialog).getByRole("button", { name: "Show older changes" }));
    expect(await within(dialog).findByText("Category set by AI")).toBeInTheDocument();
    expect(within(dialog).getAllByRole("listitem")).toHaveLength(3);
    expect(within(dialog).queryByRole("button", { name: "Show older changes" })).not.toBeInTheDocument();
    expect(historyCalls().map(([, init]) => (init as CallInit).params?.query)).toEqual([{}, { cursor: "c-2" }]);
  });

  it("reopens with one request after older changes were loaded", async () => {
    const older = change({ at: "2026-11-03T06:46:00Z", label: "Category set by AI", detail: "Shopping", actor: purser, channel: null, request_id: null });
    const { user } = renderButton((init: CallInit) =>
      init.params?.query?.cursor === "c-2"
        ? ok(history({ changes: [older], next_cursor: null }))
        : ok(history({ next_cursor: "c-2" })),
    );
    const button = screen.getByRole("button", { name: BUTTON });
    await user.click(button);
    const dialog = await screen.findByRole("dialog", { name: "History" });
    await within(dialog).findAllByRole("listitem");
    await user.click(within(dialog).getByRole("button", { name: "Show older changes" }));
    await within(dialog).findByText("Category set by AI");
    expect(historyCalls()).toHaveLength(2);
    await user.click(button);
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    await user.click(button);
    const again = await screen.findByRole("dialog", { name: "History" });
    await waitFor(() => expect(historyCalls()).toHaveLength(3));
    // The newest page only, asked for afresh; older ones on request again.
    expect((historyCalls()[2][1] as CallInit).params?.query).toEqual({});
    expect(within(again).getAllByRole("listitem")).toHaveLength(2);
    expect(within(again).getByRole("button", { name: "Show older changes" })).toBeInTheDocument();
  });

  it("gives the close button a 44 px target on a touch screen, as the History button", async () => {
    const { user } = renderButton();
    const button = screen.getByRole("button", { name: BUTTON });
    await user.click(button);
    const close = await screen.findByRole("button", { name: "Close history" });
    for (const target of [button, close]) {
      expect(target).toHaveClass("pointer-coarse:h-11", "pointer-coarse:w-11");
    }
  });

  it("has no axe violations when open", async () => {
    const { user } = renderButton();
    await user.click(screen.getByRole("button", { name: BUTTON }));
    const dialog = await screen.findByRole("dialog", { name: "History" });
    await within(dialog).findByText("From the bank feed");
    const result = await axe.run(document.body, { rules: { "color-contrast": { enabled: false } } });
    expect(result.violations.map((v) => `${v.id}: ${v.nodes.map((n) => n.target).join(", ")}`)).toEqual([]);
  });
});
