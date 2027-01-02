import { useEffect, useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { act, fireEvent, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { renderWithProviders } from "../test/render";
import { mockApi, ok } from "../test/api";
import { FakeLive } from "../test/live";
import { accountOut, budgetDetail, budgetLineOut, budgetStatus, holdingLine, portfolioAccountOut, portfolioOut, statusLine } from "../test/fixtures";
import { HoldingsTable } from "../components/HoldingsTable";
import type { components } from "../api/schema";
import { AccountHeader } from "../components/register/AccountHeader";
import { BalanceSummary } from "../components/register/BalanceSummary";
import { LinesTable } from "../pages/budgets/LinesTable";
import type { Changed } from "../lib/live";
import { AgentProvider, useAgentPageFilters, useAgentUi } from "./AgentProvider";
import { PreviousValue } from "./LiveRow";
import { createMockAgentUi } from "./testClient";
import { useLiveHighlight } from "./useLiveHighlight";

let live: FakeLive;

beforeEach(() => {
  vi.useFakeTimers();
  live = new FakeLive();
  live.install();
  vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockReturnValue(new DOMRect(16, 16, 200, 24));
});

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
});

const tick = async (ms = 0) => act(async () => { await vi.advanceTimersByTimeAsync(ms); });

/** Open the socket; the provider then reads every active query through it. */
async function open() {
  await tick(1);
  await act(async () => live.open());
  await tick(5);
}

/** A write: its row notice, then the updates of the reads it changed. */
async function write(notice: Partial<Changed> | null, ...paths: string[]) {
  if (notice) await act(async () => live.changed(notice));
  await act(async () => paths.forEach((path) => live.push(path)));
  await tick(60);
}

/** Read a subscription for attribution, answer from a test function. */
function reads<T>(path: string, answer: () => Promise<T>) {
  return async () => {
    await live.liveGet(path);
    return answer();
  };
}

it("polls while the socket is down and reads through it once it opens", async () => {
  const client = createMockAgentUi({ state: "connected" });
  const summary = vi.spyOn(client, "getSummary");
  const { unmount } = renderWithProviders(<AgentProvider client={client} isAdmin live><div /></AgentProvider>);

  await tick(1);
  expect(live.socket.url.pathname).toBe("/live");
  expect(live.socket.url.search).toBe("");
  expect(summary).toHaveBeenCalledTimes(1);
  await tick(30_001);
  expect(summary).toHaveBeenCalledTimes(2);
  // Two attempts expired while the agent panel polled. The third is still connecting.
  expect(live.sockets).toHaveLength(3);

  await act(async () => live.open());
  await tick(1);
  expect(summary).toHaveBeenCalledTimes(3);
  await tick(30_001);
  expect(summary).toHaveBeenCalledTimes(3);

  await act(async () => live.socket.onclose?.({ code: 1012 }));
  await tick(1_001);
  expect(live.sockets).toHaveLength(4);
  await act(async () => live.open());
  await tick(1);
  expect(summary).toHaveBeenCalledTimes(4);
  unmount();
  expect(live.socket.close).toHaveBeenCalledOnce();
});

it("refreshes the open thread and ongoing change evidence while the socket is down", async () => {
  let status = "Queued";
  function OpenThread() {
    const thread = useQuery({ queryKey: ["agent-requests", "thread", "open"], queryFn: async () => status });
    const changes = useQuery({
      queryKey: ["agent-requests", "changes", "open"],
      queryFn: async () => status === "Answered" ? "One recorded change" : "No recorded changes",
    });
    return <>
      <output aria-label="Open thread">{thread.data}</output>
      <output aria-label="Change evidence">{changes.data}</output>
    </>;
  }
  renderWithProviders(<AgentProvider client={createMockAgentUi()} isAdmin live><OpenThread /></AgentProvider>);
  await tick(1);
  expect(screen.getByLabelText("Open thread")).toHaveTextContent("Queued");
  status = "Answered";
  await tick(30_001);
  expect(screen.getByLabelText("Open thread")).toHaveTextContent("Answered");
  expect(screen.getByLabelText("Change evidence")).toHaveTextContent("One recorded change");
});

it("highlights the affected account figures and budget line after a transaction's updates", async () => {
  type Account = components["schemas"]["AccountOut"];
  type Status = components["schemas"]["BudgetStatusOut"];
  const lines = (spent: string) => budgetStatus({
    lines: [statusLine({ actual: spent }), statusLine({ category: "expenses.travel", actual: "40.00" })],
  });
  live.bodies.set("/accounts/checking", accountOut({ id: "checking", balance: "100.00" }));
  live.bodies.set("/budgets/b-1/status", lines("20.00"));
  mockApi({
    "GET /clock": ok({ ledger_today: "2026-11-17", timezone: "UTC" }),
    "GET /categories": ok([]),
  });
  function Ledger() {
    const account = useQuery({
      queryKey: ["account", "checking"], queryFn: () => live.liveGet<Account>("/accounts/checking"),
    }).data;
    const budget = useQuery({
      queryKey: ["budget-status", "b-1"], queryFn: () => live.liveGet<Status>("/budgets/b-1/status"),
    }).data;
    if (!account || !budget) return null;
    return (
      <>
        <div data-testid="manual-account"><AccountHeader account={account} /></div>
        <div data-testid="linked-account">
          <BalanceSummary
            snapshot={{ status: "not_connected", kind: "latest", available_balance_status: "missing", time_precision: "unknown", freshness: "unknown" }}
            accountId="connected" currency="USD" manualBalance={account.balance} selected={false}
            href="?status=unmatched" onNavigate={() => {}}
          />
        </div>
        <LinesTable
          budgetId="b-1" status={budget} detail={budgetDetail()} mode="month" month="2026-11"
          applyFrom="current" ledgerToday="2026-11-17" name={(path) => path ?? ""} onSaved={() => {}}
        />
      </>
    );
  }
  const client = createMockAgentUi({ state: "connected", customName: "Ledger Helper" });
  renderWithProviders(<AgentProvider client={client} isAdmin live><Ledger /></AgentProvider>);
  await open();
  const manual = screen.getByTestId("manual-account");
  const linked = screen.getByTestId("linked-account");
  expect(manual).toHaveTextContent("$100.00");
  expect(linked).toHaveTextContent("$100.00");
  expect(document.querySelector("[data-agent-live]")).toBeNull();

  live.bodies.set("/accounts/checking", accountOut({ id: "checking", balance: "93.00" }));
  live.bodies.set("/budgets/b-1/status", lines("27.00"));
  await write(
    { entities: [{ type: "transaction", id: "transaction" }], request_ids: ["request"] },
    "/accounts/checking", "/budgets/b-1/status",
  );
  expect(manual.querySelector("[data-agent-live]")).toHaveTextContent("$93.00");
  expect(linked.querySelector("[data-agent-live]")).toHaveTextContent("$93.00");
  expect(manual.querySelector("del")).toHaveTextContent("$100.00");
  expect(linked.querySelector("del")).toHaveTextContent("$100.00");
  expect(linked).not.toHaveTextContent("Ledger Helper");
  expect(manual).not.toHaveTextContent("Ledger Helper");
  const rows = screen.getAllByTestId("budget-line");
  expect(rows[0]).toHaveAttribute("data-agent-live");
  expect(within(rows[0]).getAllByText("$27.00").length).toBeGreaterThan(0);
  expect(rows[0].querySelector('[data-col="actual"] del')).toHaveTextContent("$20.00");
  expect(rows[0]).not.toHaveTextContent("Ledger Helper");
  expect(rows[1]).not.toHaveAttribute("data-agent-live");

  // A notice whose write changed nothing on screen leaves the glow as it is.
  await write({ entities: [{ type: "transaction", id: "unrelated-transaction" }] });
  await tick(1_000);
  expect(manual.querySelector("[data-agent-live]")).toHaveTextContent("$93.00");
  expect(rows[0]).toHaveAttribute("data-agent-live");
  await tick(3_000);
  expect(document.querySelector("[data-agent-live]")).toBeNull();
});

function HighlightProbe({ value }: { value?: string }) {
  const element = useRef<HTMLDivElement>(null);
  const highlight = useLiveHighlight("account", "checking", { value }, element);
  return <div ref={element} {...highlight?.props} aria-label="Balance">
    {value}{highlight?.agent && <span>Agent wrote this</span>}
    <PreviousValue previous={highlight?.previous("value")} current={value} />
  </div>;
}

it("glows a named row whose write changed no subscription", async () => {
  live.bodies.set("/accounts/checking", { value: "100.00" });
  function Account() {
    const { data } = useQuery({ queryKey: ["account", "checking"], queryFn: reads("/accounts/checking", async () => "100.00") });
    return <HighlightProbe value={data} />;
  }
  renderWithProviders(<AgentProvider client={createMockAgentUi()} isAdmin live><Account /></AgentProvider>);
  await open();
  await write({ entities: [{ type: "account", id: "checking" }], request_ids: ["request"] });
  const balance = screen.getByLabelText("Balance");
  expect(balance).not.toHaveAttribute("data-agent-live");
  await tick(1_000);
  expect(balance).toHaveAttribute("data-agent-live");
  expect(balance).toHaveTextContent("Agent wrote this");
  expect(balance.querySelector("del")).toBeNull();
});

it.each(["93.00", "89.00"])("keeps the update independent of a manual refresh displaying %s", async (manual) => {
  let finishNotice!: (value: string) => void;
  live.bodies.set("/accounts/checking", { n: 1 });
  const ledger = vi.fn(async () => manual)
    .mockImplementationOnce(async () => "100.00")
    .mockImplementationOnce(async () => "100.00")
    .mockImplementationOnce(() => new Promise((resolve) => { finishNotice = resolve; }));
  function Account() {
    const { data } = useQuery({ queryKey: ["account", "checking"], queryFn: reads("/accounts/checking", ledger) });
    return <HighlightProbe value={data} />;
  }
  const { queryClient } = renderWithProviders(
    <AgentProvider client={createMockAgentUi()} isAdmin live><Account /></AgentProvider>,
  );
  await open();
  const balance = screen.getByLabelText("Balance");
  expect(balance).toHaveTextContent("100.00");
  live.bodies.set("/accounts/checking", { n: 2 });
  await write({ entities: [{ type: "account", id: "checking" }], request_ids: ["request"] }, "/accounts/checking");
  expect(ledger).toHaveBeenCalledTimes(3);
  if (manual === "89.00") await act(async () => finishNotice("93.00"));
  await act(async () => queryClient.invalidateQueries({ queryKey: ["account", "checking"] }));
  await tick(5);
  expect(balance).toHaveTextContent(manual);
  if (manual === "93.00") {
    expect(balance).not.toHaveAttribute("data-agent-live");
    await act(async () => finishNotice("93.00"));
    await tick(5);
    expect(balance.querySelector("del")).toHaveTextContent("100.00");
  } else {
    expect(balance.querySelector("del")).toBeNull();
  }
  expect(balance).toHaveTextContent(manual);
  expect(balance).toHaveAttribute("data-agent-live");
  expect(balance).toHaveTextContent("Agent wrote this");
});

it("refreshes without a glow after an ID-free notice", async () => {
  live.bodies.set("/accounts/checking", { n: 1 });
  const ledger = vi.fn(async () => "100.00");
  function Account() {
    const { data } = useQuery({ queryKey: ["account", "checking"], queryFn: reads("/accounts/checking", ledger) });
    return <HighlightProbe value={data} />;
  }
  renderWithProviders(<AgentProvider client={createMockAgentUi()} isAdmin live><Account /></AgentProvider>);
  await open();
  ledger.mockResolvedValue("90.00");
  live.bodies.set("/accounts/checking", { n: 2 });
  await write({ bulk: true }, "/accounts/checking");
  const balance = screen.getByLabelText("Balance");
  expect(balance).toHaveTextContent("90.00");
  expect(balance).not.toHaveAttribute("data-agent-live");
});

it("drops a glow when the displayed period changes during its own refresh", async () => {
  let finishNovember!: (value: string) => void;
  live.bodies.set("/budgets/b-1/status", { month: "2026-11", n: 1 });
  live.bodies.set("/budgets/b-1/history", { month: "2026-10", n: 1 });
  const november = vi.fn(async () => "100.00")
    .mockImplementationOnce(async () => "110.00")
    .mockImplementationOnce(async () => "110.00")
    .mockImplementationOnce(() => new Promise((resolve) => { finishNovember = resolve; }));
  const october = vi.fn(async () => "185.00").mockImplementationOnce(async () => "200.00");
  function PeriodBalance() {
    const [period, setPeriod] = useState("2026-11");
    useAgentPageFilters({ period });
    const { data } = useQuery({
      queryKey: ["budget-status", period],
      queryFn: period === "2026-11"
        ? reads("/budgets/b-1/status", november)
        : reads("/budgets/b-1/history", october),
    });
    return <>
      <button type="button" onClick={() => setPeriod("2026-10")}>October</button>
      <HighlightProbe value={data} />
    </>;
  }
  renderWithProviders(<AgentProvider client={createMockAgentUi()} isAdmin live><PeriodBalance /></AgentProvider>);
  await open();
  const balance = screen.getByLabelText("Balance");
  expect(balance).toHaveTextContent("110.00");
  live.bodies.set("/budgets/b-1/status", { month: "2026-11", n: 2 });
  await write({ entities: [{ type: "account", id: "checking" }], request_ids: ["request"] }, "/budgets/b-1/status");
  expect(november).toHaveBeenCalledTimes(3);
  fireEvent.click(screen.getByRole("button", { name: "October" }));
  await tick(5);
  expect(balance).toHaveTextContent("200.00");
  expect(balance).not.toHaveAttribute("data-agent-live");
  live.bodies.set("/budgets/b-1/history", { month: "2026-10", n: 2 });
  await write({ entities: [{ type: "account", id: "checking" }], request_ids: ["request"] }, "/budgets/b-1/history");
  expect(balance).toHaveTextContent("185.00");
  expect(balance.querySelector("del")).toHaveTextContent("200.00");
  expect(balance).toHaveTextContent("Agent wrote this");
  await act(async () => finishNovember("100.00"));
  await tick(5);
  expect(balance).toHaveTextContent("185.00");
  expect(balance).not.toHaveTextContent("110.00");
});

it("highlights a budget line that becomes seasonal at the same current target", async () => {
  type Detail = components["schemas"]["BudgetDetailOut"];
  type Status = components["schemas"]["BudgetStatusOut"];
  live.bodies.set("/budgets/b-1", budgetDetail({ lines: [budgetLineOut({ month_amounts: null })] }));
  live.bodies.set("/budgets/b-1/status", budgetStatus({ lines: [statusLine()] }));
  mockApi({ "GET /categories": ok([]), "GET /clock": ok({ ledger_today: "2026-11-17", timezone: "UTC" }) });
  function Budget() {
    const detail = useQuery({ queryKey: ["budgets", "detail", "b-1"], queryFn: () => live.liveGet<Detail>("/budgets/b-1") }).data;
    const status = useQuery({ queryKey: ["budget-status", "b-1", "2026-11"], queryFn: () => live.liveGet<Status>("/budgets/b-1/status") }).data;
    return detail && status && (
      <LinesTable budgetId="b-1" status={status} detail={detail} mode="month" month="2026-11"
        applyFrom="current" ledgerToday="2026-11-17" name={(path) => path ?? ""} onSaved={() => {}} />
    );
  }
  renderWithProviders(<AgentProvider client={createMockAgentUi()} isAdmin live><Budget /></AgentProvider>);
  await open();
  const row = screen.getByTestId("budget-line");
  expect(row).not.toHaveTextContent("seasonal");
  live.bodies.set("/budgets/b-1", budgetDetail({
    lines: [budgetLineOut({ month_amounts: [...Array<null>(11).fill(null), "650.00"] })],
  }));
  await write({ entities: [{ type: "budget", id: "b-1" }], request_ids: ["request"] }, "/budgets/b-1");
  expect(row).toHaveTextContent("seasonal");
  expect(row).toHaveAttribute("data-agent-live");
  expect(row.querySelector("del")).toHaveTextContent("Monthly");
});

it("emits row notices before the refresh, and refreshes only the queries whose reads changed", async () => {
  live.bodies.set("/budgets/b-1/status", { n: 1 });
  live.bodies.set("/agent-requests/item", { status: "queued" });
  const ledger = vi.fn(async () => "value");
  const thread = vi.fn(async () => "thread");
  const observed = vi.fn<(change: Changed) => void>();
  function Observer() {
    const subscribe = useAgentUi()?.subscribeChanged;
    useQuery({ queryKey: ["budgets", "status"], queryFn: reads("/budgets/b-1/status", ledger) });
    useQuery({ queryKey: ["agent-requests", "thread", "item"], queryFn: reads("/agent-requests/item", thread) });
    useEffect(() => subscribe?.(observed), [subscribe]);
    return null;
  }
  renderWithProviders(<AgentProvider client={createMockAgentUi({ state: "connected" })} isAdmin live><Observer /></AgentProvider>);
  await open();
  const reads0 = ledger.mock.calls.length;
  let readsAtNotice: number | undefined;
  observed.mockImplementation(() => { readsAtNotice = ledger.mock.calls.length; });

  const change = { entities: [{ type: "transaction", id: "txn" }], request_ids: ["item"] };
  live.bodies.set("/budgets/b-1/status", { n: 2 });
  await write(change, "/budgets/b-1/status");
  expect(observed).toHaveBeenCalledWith(expect.objectContaining(change));
  expect(readsAtNotice).toBe(reads0);
  expect(ledger).toHaveBeenCalledTimes(reads0 + 1);
  const threads = thread.mock.calls.length;
  live.bodies.set("/agent-requests/item", { status: "answered" });
  await write(null, "/agent-requests/item");
  expect(thread).toHaveBeenCalledTimes(threads + 1);
  expect(ledger).toHaveBeenCalledTimes(reads0 + 1);
});

it("glows a holding row its position's write names, and the rows whose figures moved (#1341 2c)", async () => {
  type Portfolio = components["schemas"]["PortfolioOut"];
  const held = (exco: string, acme: string) => portfolioOut([portfolioAccountOut({
    account_id: "a-1",
    lines: [
      { ...holdingLine({ symbol: "EXCO", source: "manual", position_id: "pos-1", market_value: exco }), manual_price: false, short_term_gain: null, long_term_gain: null },
      { ...holdingLine({ symbol: "ACME", market_value: acme }), manual_price: false, short_term_gain: null, long_term_gain: null },
      { ...holdingLine({ symbol: "STILL", market_value: "5.0000" }), manual_price: false, short_term_gain: null, long_term_gain: null },
    ],
  })]);
  live.bodies.set("/holdings/portfolio", held("100.0000", "50.0000"));
  mockApi({ "GET /agent-requests": ok([]) });
  function Holdings() {
    const { data } = useQuery({
      queryKey: ["holdings-portfolio"], queryFn: () => live.liveGet<Portfolio>("/holdings/portfolio"),
    });
    return data ? <HoldingsTable data={data} columns="simple" find="" accountPage /> : null;
  }
  const client = createMockAgentUi({ state: "connected", customName: "Ledger Helper" });
  renderWithProviders(<AgentProvider client={client} isAdmin live><Holdings /></AgentProvider>);
  await open();
  const row = (symbol: string) => screen.getAllByRole("row").find((r) => r.textContent?.includes(symbol))!;
  expect(row("EXCO")).toHaveTextContent("$100.00");

  live.bodies.set("/holdings/portfolio", held("120.0000", "60.0000"));
  await write({ entities: [{ type: "position", id: "pos-1" }], request_ids: ["request"] }, "/holdings/portfolio");
  expect(row("EXCO")).toHaveAttribute("data-agent-live");
  expect(row("EXCO")).toHaveTextContent("$120.00");
  expect(row("EXCO")).toHaveTextContent("Ledger Helper");
  // A row whose figures the same write moved glows without the agent's name.
  expect(row("ACME")).toHaveAttribute("data-agent-live");
  expect(row("ACME")).not.toHaveTextContent("Ledger Helper");
  expect(row("STILL")).not.toHaveAttribute("data-agent-live");
});

it("restores the original value on reconnect even if HTTP showed a different value in between", async () => {
  const path = "/accounts/checking";
  function Account() {
    const { data } = useQuery({ queryKey: ["account"], queryFn: () => live.liveGet<string>(path) });
    return <output aria-label="Account name">{data}</output>;
  }
  live.bodies.set(path, "Checking");
  const { queryClient } = renderWithProviders(
    <AgentProvider client={createMockAgentUi()} isAdmin live><Account /></AgentProvider>,
  );
  await open();
  const name = screen.getByLabelText("Account name");
  expect(name).toHaveTextContent("Checking");
  await act(async () => live.socket.onclose?.({ code: 1012 }));
  live.bodies.set(path, "Daily");
  await act(async () => { await queryClient.invalidateQueries({ queryKey: ["account"] }); });
  await tick(5);
  expect(name).toHaveTextContent("Daily");
  live.bodies.set(path, "Checking");
  await tick(1_000);
  await open();
  expect(live.socket.sent).toContainEqual(expect.objectContaining({ path, etag: live.etag(path) }));
  expect(name).toHaveTextContent("Checking");
});
