import { act, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { Link } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import Schedules from "../pages/Schedules";
import { fail, mockApi, ok } from "../test/api";
import { renderWithProviders } from "../test/render";
import { AgentProvider, useAgentPageFilters, useAgentUi } from "./AgentProvider";
import { createMockAgentUi } from "./testClient";
import { Pickable } from "./Pickable";
import { pickItems } from "./PickLayer";
import { figureAnchor, performanceFilters } from "./performanceAnchors";
import { startingQuestions, type Anchor } from "./types";

beforeEach(() => {
  mockApi({
    "GET /agent-requests": ok([]),
    "GET /agent-requests/{id}": fail(404, "Request not found"),
    "GET /clock": ok({ ledger_today: "2026-12-12", timezone: "UTC" }),
  });
  vi.stubGlobal("ResizeObserver", class {
    observe() {}
    unobserve() {}
    disconnect() {}
  });
});
afterEach(() => vi.unstubAllGlobals());

const checking = { kind: "account" as const, account_id: "checking" };
const transaction = { kind: "transaction" as const, transaction_id: "groceries" };
const annual = { kind: "budget_line" as const, budget_id: "household", category: "expenses.food", period: "2026" };

function PickPage() {
  const ui = useAgentUi();
  useAgentPageFilters({ q: "groceries" });
  return (
    <>
      <h1>Sample ledger</h1>
      <Pickable anchor={checking} label="Account · Checking">
        <div><button type="button">Checking</button></div>
      </Pickable>
      <Pickable anchor={transaction} label="Transaction · Grove Market">
        <div><button type="button">Grove Market</button></div>
      </Pickable>
      <Pickable anchor={annual} label="Budget line · Food · 2026">
        <div>Food</div>
      </Pickable>
      <Link to="/spending">Go to Spending</Link>
      {ui?.panel && <output aria-label="Open thread">{ui.panel.threadId}</output>}
      {ui?.activeChangeId && <output aria-label="Sent change">{ui.activeChangeId}</output>}
    </>
  );
}

function demo(options?: Parameters<typeof createMockAgentUi>[0], admin = true) {
  const client = createMockAgentUi(options);
  const send = vi.spyOn(client, "send");
  const clear = vi.spyOn(client, "clear");
  const save = vi.spyOn(client, "save");
  const view = renderWithProviders(
    <AgentProvider isAdmin={admin} client={client}><PickPage /></AgentProvider>,
    { route: "/accounts/checking?token=unrelated-address-value" },
  );
  for (const element of view.container.querySelectorAll("[data-agent-pickable]")) {
    // jsdom does not lay out the page. These are the visible adapters.
    const rect = new DOMRect(10, 20, 200, 40);
    Object.defineProperty(element, "getClientRects", { value: () => [rect] });
    Object.defineProperty(element, "getBoundingClientRect", { value: () => rect });
  }
  return { ...view, send, clear, save };
}

describe("the agent group", () => {
  it.each([
    { options: { state: "connected" as const }, state: "connected" },
    { options: { state: "connected" as const, claimed: 1 }, state: "working" },
    { options: { state: "connected" as const, answeredUnseen: 1 }, state: "1 new answer" },
    { options: { state: "disconnected" as const, queued: 2 }, state: "not connected" },
  ])("enables the request buttons when $state", async ({ options, state }) => {
    demo(options);
    expect(await screen.findByText(state)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Ask Agent" })).not.toHaveAttribute("aria-disabled");
    expect(screen.getByRole("button", { name: "Have Agent change…" })).not.toHaveAttribute("aria-disabled");
  });

  it("shows the working state and an unseen-answer badge together", async () => {
    demo({ state: "connected", claimed: 1, answeredUnseen: 2 });
    const status = await screen.findByRole("button", { name: /^Agent working.*2 new answers$/ });
    expect(within(status).getByText("2")).toBeInTheDocument();
  });

  it("offers connect steps and disables asking when it has never heard from an agent", async () => {
    const { user } = demo({ state: "never" });
    const connect = await screen.findByRole("button", { name: "Connect your AI agent" });
    const ask = screen.getByRole("button", { name: "Ask Agent" });
    expect(ask).toHaveAttribute("aria-disabled", "true");
    await user.click(ask);
    expect(screen.queryByText(/Pick what to ask/)).not.toBeInTheDocument();
    await user.click(connect);
    expect(await screen.findByRole("dialog", { name: "Connect your AI agent" })).toBeInTheDocument();
    expect(screen.getByText(/\/agent-ui\/socket with your Purser token/)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Create a token…" })).toHaveAttribute("href", "/settings/agents");
  });

  it("hides the group when the feature is off", async () => {
    const { queryClient } = demo({ enabled: false });
    await waitFor(() => expect(queryClient.isFetching()).toBe(0));
    expect(screen.queryByRole("group", { name: /Your AI agent/ })).not.toBeInTheDocument();
  });

  it("shows a count and clears only after confirmation from a member", async () => {
    const { user, clear } = demo({ state: "disconnected", queued: 3 }, false);
    await user.click(await screen.findByRole("button", { name: "3 queued" }));
    let dialog = screen.getByRole("dialog", { name: "Queue" });
    expect(within(dialog).getByText("3 waiting for Agent")).toBeInTheDocument();
    expect(within(dialog).getByText(/expire after 7 days/)).toBeInTheDocument();
    await user.click(within(dialog).getByRole("button", { name: "Clear queue" }));
    expect(clear).not.toHaveBeenCalled();
    expect(within(dialog).getByText("Clear 3 items? They are not sent to your agent.")).toBeInTheDocument();
    await user.click(within(dialog).getByRole("button", { name: "Cancel" }));
    dialog = screen.getByRole("dialog", { name: "Queue" });
    await user.click(within(dialog).getByRole("button", { name: "Clear queue" }));
    await user.click(within(dialog).getByRole("button", { name: "Clear 3 items" }));
    await waitFor(() => expect(screen.queryByRole("button", { name: "3 queued" })).not.toBeInTheDocument());
    expect(clear).toHaveBeenCalledTimes(1);
  });

  it("offers member instructions and no controls that require an admin", async () => {
    const { user } = demo({ state: "never" }, false);
    await user.click(await screen.findByRole("button", { name: "Connect your AI agent" }));
    expect(screen.getByText("Ask a Purser admin to create a token for your agent.")).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "Create a token…" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Not now" })).not.toBeInTheDocument();
  });

  it("requires confirmation before an admin hides the tools", async () => {
    const { user, save } = demo({ state: "never" });
    await user.click(await screen.findByRole("button", { name: "Connect your AI agent" }));
    await user.click(screen.getByRole("button", { name: "Not now" }));
    expect(save).not.toHaveBeenCalled();
    expect(screen.getByText(/Hide the agent tools for everyone/)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Hide agent tools" }));
    await waitFor(() => expect(screen.queryByRole("group", { name: /Your AI agent/ })).not.toBeInTheDocument());
    expect(save).toHaveBeenCalledWith({ enabled: false });
  });
});

describe("picking and sending", () => {
  it("preserves twenty selected items when another is clicked", () => {
    const pick = (index: number) => ({
      anchor: { kind: "transaction" as const, transaction_id: String(index) },
      label: `Row ${index}`,
    });
    const items = Array.from({ length: 20 }, (_, index) => pick(index));
    expect(pickItems(items, pick(20))).toEqual(items);
    const reordered = pickItems(items, pick(0));
    expect(reordered).toHaveLength(20);
    expect(reordered.at(-1)).toEqual(items[0]);
  });

  it("moves focus through pickables in page order and restores it on Esc", async () => {
    const { user } = demo({ state: "connected" });
    const ask = await screen.findByRole("button", { name: "Ask Agent" });
    await user.click(ask);
    expect(ask).toHaveAttribute("aria-pressed", "true");
    await user.tab();
    expect(screen.getByRole("button", { name: "Checking" }).parentElement).toHaveFocus();
    await user.tab();
    expect(screen.getByRole("button", { name: "Grove Market" }).parentElement).toHaveFocus();
    await user.tab({ shift: true });
    expect(screen.getByRole("button", { name: "Checking" }).parentElement).toHaveFocus();
    await user.keyboard("{Escape}");
    expect(ask).toHaveFocus();
    expect(ask).toHaveAttribute("aria-pressed", "false");
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("selects with Enter, retains a draft on Esc and outside click, and sends a question", async () => {
    const { user, send } = demo({ state: "connected" });
    const ask = await screen.findByRole("button", { name: "Ask Agent" });
    await user.click(ask);
    await user.tab();
    await user.keyboard("{Enter}");
    let composer = await screen.findByRole("dialog", { name: "Ask Agent" });
    const text = within(composer).getByRole("textbox", { name: "Your message" });
    expect(text).toHaveFocus();
    await user.type(text, "Where did this go?");
    await user.keyboard("{Escape}");
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    const page = screen.getByRole("button", { name: "Ask about this page" });
    await user.click(page);
    expect(screen.getByRole("textbox")).toHaveValue("Where did this go?");
    await user.click(screen.getByRole("heading", { name: "Sample ledger" }));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    await user.click(page);
    composer = screen.getByRole("dialog", { name: "Ask Agent" });
    const submit = within(composer).getAllByRole("button", { name: /^Ask$/ })
      .find((button) => button.getAttribute("type") === "submit")!;
    await user.click(submit);
    await waitFor(() => expect(send).toHaveBeenCalledTimes(1));
    expect(send.mock.calls[0][0]).toMatchObject({
      mode: "question",
      text: "Where did this go?",
      view: { route: "/accounts/checking", filters: { q: "groceries" } },
      anchors: [{ kind: "page", route: "/accounts/checking", filters: { q: "groceries" } }],
    });
    expect(send.mock.calls[0][0].view.filters).toEqual({ q: "groceries" });
    expect(await screen.findByLabelText("Open thread")).not.toBeEmptyDOMElement();
    await user.click(page);
    expect(screen.getByRole("textbox")).toHaveValue("");
  });

  it("Shift-clicks mixed anchors, shows the correct mode wording, removes a chip and sends a change", async () => {
    const { user, send } = demo({ state: "disconnected" });
    await user.click(await screen.findByRole("button", { name: "Have Agent change…" }));
    fireEvent.click(screen.getByRole("button", { name: "Checking" }), { shiftKey: true });
    fireEvent.click(screen.getByRole("button", { name: "Grove Market" }), { shiftKey: true });
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    await user.click(screen.getByText("Food", { exact: true }));
    const composer = await screen.findByRole("dialog", { name: "Have Agent change something" });
    expect(within(composer).getByText("Budget line · Food · 2026")).toBeInTheDocument();
    expect(within(composer).getByText("Not connected. This waits in the queue.")).toBeInTheDocument();
    expect(within(composer).getByText(/may change what its access allows/)).toBeInTheDocument();
    await user.type(within(composer).getByRole("textbox"), "Adjust the target.");
    await user.click(within(screen.getByRole("group", { name: "Request mode" })).getByRole("button", { name: "Ask" }));
    expect(screen.getByText(/asked to answer only and change nothing/)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Have it change something" }));
    expect(screen.getByRole("textbox")).toHaveValue("Adjust the target.");
    await user.click(screen.getByRole("button", { name: "Remove Account · Checking" }));
    await user.click(screen.getByRole("textbox"));
    await user.keyboard("{Control>}{Enter}{/Control}");
    await waitFor(() => expect(send).toHaveBeenCalledWith(expect.objectContaining({
      mode: "change",
      anchors: [transaction, annual],
    })));
    expect(await screen.findByLabelText("Sent change")).not.toBeEmptyDOMElement();
  });

  it("retains a reopened draft when the earlier send finishes", async () => {
    const { user, send } = demo({ state: "connected" });
    let finishSend!: (result: { id: string }) => void;
    send.mockImplementationOnce(() => new Promise((resolve) => { finishSend = resolve; }));
    const page = await screen.findByRole("button", { name: "Ask about this page" });
    await user.click(page);
    await user.type(screen.getByRole("textbox"), "Review these rows.");
    await user.keyboard("{Control>}{Enter}{/Control}");
    await waitFor(() => expect(send).toHaveBeenCalledTimes(1));

    await user.keyboard("{Escape}");
    await user.click(page);
    await user.click(screen.getByRole("button", { name: "Have it change something" }));
    await act(async () => finishSend({ id: "earlier-request" }));

    const dialog = screen.getByRole("dialog", { name: "Have Agent change something" });
    expect(within(dialog).getByRole("textbox")).toHaveValue("Review these rows.");
    expect(screen.queryByLabelText("Open thread")).not.toBeInTheDocument();
  });

  it("tracks the accepted change independently of edits to the pending draft", async () => {
    const { user, send } = demo({ state: "connected" });
    let finishSend!: (result: { id: string }) => void;
    send.mockImplementationOnce(() => new Promise((resolve) => { finishSend = resolve; }));
    await user.click(await screen.findByRole("button", { name: "Ask about this page" }));
    await user.click(screen.getByRole("button", { name: "Have it change something" }));
    const message = screen.getByRole("textbox", { name: "Your message" });
    await user.type(message, "Update the target.");
    await user.keyboard("{Control>}{Enter}{/Control}");
    await waitFor(() => expect(send).toHaveBeenCalledWith(expect.objectContaining({
      mode: "change",
      text: "Update the target.",
    })));

    await user.type(message, " Follow up next month.");
    await act(async () => finishSend({ id: "accepted-change" }));

    expect(message).toHaveValue("Update the target. Follow up next month.");
    expect(screen.getByLabelText("Sent change")).toHaveTextContent("accepted-change");
  });

  it("includes the visible Bills & income status in the page anchor and request view", async () => {
    mockApi({
      "GET /accounts": ok([]),
      "GET /schedules": ok([]),
      "GET /categories": ok([]),
      "GET /suggestions/counts": ok({ total: 0 }),
    });
    const client = createMockAgentUi({ state: "connected" });
    const send = vi.spyOn(client, "send");
    const { user } = renderWithProviders(
      <AgentProvider client={client} isAdmin><Schedules /></AgentProvider>,
      { route: "/schedules" },
    );
    await user.selectOptions(await screen.findByRole("combobox", { name: "Show status" }), "paused");
    await user.click(await screen.findByRole("button", { name: "Ask about this page" }));
    await user.type(screen.getByRole("textbox"), "Summarize this list.");
    await user.keyboard("{Control>}{Enter}{/Control}");
    await waitFor(() => expect(send).toHaveBeenCalledWith(expect.objectContaining({
      view: { route: "/schedules", filters: { status: "paused" } },
      anchors: [expect.objectContaining({ kind: "page", route: "/schedules", filters: { status: "paused" } })],
    })));
  });

  it("excludes admin audit identifiers from both stored filter sets", async () => {
    const client = createMockAgentUi({ state: "connected" });
    const send = vi.spyOn(client, "send");
    const { user } = renderWithProviders(
      <AgentProvider client={client} isAdmin><h1>Audit log</h1></AgentProvider>,
      { route: "/settings/audit?view=technical&integration_id=private-integration&request_id=private-request" },
    );
    await user.click(await screen.findByRole("button", { name: "Ask about this page" }));
    await user.type(screen.getByRole("textbox"), "What should I look for here?");
    await user.keyboard("{Control>}{Enter}{/Control}");
    await waitFor(() => expect(send).toHaveBeenCalledOnce());
    const request = send.mock.calls[0][0];
    expect(request.view.filters).toEqual({ view: "technical" });
    expect(request.anchors[0]).toMatchObject({ kind: "page", filters: { view: "technical" } });
    expect(request.anchors[0]).not.toHaveProperty("filters.integration_id");
    expect(request.anchors[0]).not.toHaveProperty("filters.request_id");
  });

  it("drops the draft when navigating away", async () => {
    const { user } = demo({ state: "connected" });
    const page = await screen.findByRole("button", { name: "Ask about this page" });
    await user.click(page);
    await user.type(screen.getByRole("textbox"), "Old draft");
    await user.keyboard("{Escape}");
    await user.click(screen.getByRole("link", { name: "Go to Spending" }));
    await user.click(page);
    expect(screen.getByRole("textbox")).toHaveValue("");
  });
});

describe("starting questions (#1344 E, decision 331)", () => {
  const gain = figureAnchor("your_gain", { group: "retirement" }, { period: "3y", benchmarks: [] });

  function FigurePage() {
    useAgentPageFilters(performanceFilters({
      scope: { group: "retirement" }, view: { period: "3y", benchmarks: [], end: "2026-06-30" }, extra: { tab: "performance" },
    }));
    return (
      <Pickable anchor={gain} label="Your gain · +$40.00">
        <div>Your gain</div>
      </Pickable>
    );
  }

  it("offers the picked kind's questions in its mode, to send or edit, with the view", async () => {
    const client = createMockAgentUi({ state: "connected" });
    const send = vi.spyOn(client, "send");
    const { user } = renderWithProviders(
      <AgentProvider isAdmin client={client}><FigurePage /></AgentProvider>,
      { route: "/investments?tab=performance" },
    );
    await user.click(await screen.findByRole("button", { name: "Ask Agent" }));
    await user.click(screen.getByText("Your gain"));
    const composer = await screen.findByRole("dialog", { name: "Ask Agent" });
    const offered = await within(composer).findByRole("list", { name: "Starting questions" });
    expect(within(offered).getAllByRole("button").map((b) => b.textContent)).toEqual([
      "How is this figure worked out?", "Which holdings helped most and which hurt?",
    ]);
    await user.click(within(offered).getByRole("button", { name: "How is this figure worked out?" }));
    const text = within(composer).getByRole("textbox", { name: "Your message" });
    expect(text).toHaveValue("How is this figure worked out?");
    expect(text).toHaveFocus();
    // The figure kind has none for a change.
    await user.click(within(composer).getByRole("button", { name: "Have it change something" }));
    expect(within(composer).queryByRole("list", { name: "Starting questions" })).not.toBeInTheDocument();
    await user.click(within(screen.getByRole("group", { name: "Request mode" })).getByRole("button", { name: "Ask" }));
    await user.type(text, " Briefly.");
    await user.keyboard("{Control>}{Enter}{/Control}");
    await waitFor(() => expect(send).toHaveBeenCalledTimes(1));
    expect(send.mock.calls[0][0]).toEqual({
      mode: "question",
      text: "How is this figure worked out? Briefly.",
      anchors: [{ kind: "figure", figure: "your_gain", group: "retirement", period: "3y", benchmark: [] }],
      view: {
        route: "/investments",
        filters: { tab: "performance", group: "retirement", period: "3y", as_of: "2026-06-30", benchmark: ["none"] },
      },
    });
  });

  it("offers none for several items when there is no set for several", () => {
    const questions = { figure: { question: ["Example?"], change: [] } };
    const item = (anchor: Anchor) => ({ anchor, label: anchor.kind });
    expect(startingQuestions(questions, { mode: "question", items: [item(gain)] })).toEqual(["Example?"]);
    expect(startingQuestions(questions, { mode: "question", items: [item(gain), item(checking)] })).toEqual([]);
    expect(startingQuestions(undefined, { mode: "question", items: [item(gain)] })).toEqual([]);
  });
});

describe("several items in one request (#1341 2c)", () => {
  it("adds another item from the popover, keeping the mode and the words, and sends them together", async () => {
    const { user, send } = demo({ state: "connected" });
    await user.click(await screen.findByRole("button", { name: "Have Agent change…" }));
    await user.click(screen.getByText("Grove Market"));
    let composer = await screen.findByRole("dialog", { name: "Have Agent change something" });
    await user.type(within(composer).getByRole("textbox", { name: "Your message" }), "Compare these two.");
    await user.click(within(composer).getByRole("button", { name: "+ add another item" }));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(screen.getByRole("status")).toHaveTextContent("Click another item to add it to your request.");
    await user.click(screen.getByText("Checking"));
    composer = await screen.findByRole("dialog", { name: "Have Agent change something" });
    const picked = within(composer).getByRole("list", { name: "Picked items" });
    expect(within(picked).getAllByRole("listitem").map((item) => item.textContent))
      .toEqual(["Transaction · Grove Market", "Account · Checking"]);
    expect(within(composer).getByRole("textbox", { name: "Your message" })).toHaveValue("Compare these two.");
    // Two items: the questions for several, in the request's mode (none for a change).
    expect(within(composer).queryByRole("list", { name: "Starting questions" })).not.toBeInTheDocument();
    await user.click(within(composer).getByRole("button", { name: "Ask" }));
    const offered = await within(composer).findByRole("list", { name: "Starting questions" });
    expect(within(offered).getAllByRole("button").map((b) => b.textContent))
      .toEqual(["Compare these.", "Which did better over the period, and why?"]);
    await user.click(within(composer).getByRole("button", { name: "Have it change something" }));
    await user.click(within(composer).getByRole("button", { name: /^Send to Agent/ }));
    await waitFor(() => expect(send).toHaveBeenCalledOnce());
    expect(send.mock.calls[0][0]).toMatchObject({ mode: "change", text: "Compare these two.", anchors: [transaction, checking] });
  });

  it("goes back to the request as it was when the extra pick is cancelled", async () => {
    const { user } = demo({ state: "connected" });
    await user.click(await screen.findByRole("button", { name: "Ask Agent" }));
    await user.click(screen.getByText("Food"));
    await user.click(within(await screen.findByRole("dialog", { name: "Ask Agent" })).getByRole("button", { name: "+ add another item" }));
    await user.keyboard("{Escape}");
    const composer = await screen.findByRole("dialog", { name: "Ask Agent" });
    expect(within(within(composer).getByRole("list", { name: "Picked items" })).getAllByRole("listitem")).toHaveLength(1);
  });
});

describe("starting questions by variant (#1341 2c)", () => {
  const item = (anchor: Anchor) => ({ anchor, label: anchor.kind });
  const questions = {
    chart: { question: ["Any chart?"], change: [] },
    "chart.investment_performance": { question: ["Growth?"], change: [] },
    lot: { question: ["This lot?"], change: [] },
    "lot.not_in_a_lot": { question: ["Which purchases?"], change: [] },
    "lot.over_count": { question: ["Which sale?"], change: [] },
    many: { question: ["Compare these."], change: [] },
  };
  const spending: Anchor = { kind: "chart", chart: "spending", range: "1y" };
  const growth: Anchor = { kind: "chart", chart: "investment_performance", range: "1y" };
  const lot: Anchor = { kind: "lot", account_id: "a", symbol: "QHOLD", lot_id: "l" };
  const rest: Anchor = { kind: "lot", account_id: "a", symbol: "QHOLD" };

  it("offers a chart's or the shares in no lot's own, else the kind's, and for several items their own", () => {
    const ask = (...anchors: Anchor[]) => startingQuestions(questions, { mode: "question", items: anchors.map(item) });
    expect(ask(spending)).toEqual(["Any chart?"]);
    expect(ask(growth)).toEqual(["Growth?"]);
    expect(ask(lot)).toEqual(["This lot?"]);
    expect(ask(rest)).toEqual(["Which purchases?"]);
    // More than one item, of any kinds: the questions for several.
    expect(ask(spending, growth)).toEqual(["Compare these."]);
    expect(ask(lot, rest)).toEqual(["Compare these."]);
    expect(ask(lot, spending)).toEqual(["Compare these."]);
    expect(startingQuestions(questions, { mode: "change", items: [item(lot), item(rest)] })).toEqual([]);
  });

  it("offers the questions an item names when its anchor alone does not tell them (#1324)", () => {
    const overCount = { ...item(rest), questions: "lot.over_count" };
    expect(startingQuestions(questions, { mode: "question", items: [overCount] })).toEqual(["Which sale?"]);
  });
});
