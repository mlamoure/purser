import { act, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { apiMock, fail, mockApi, ok } from "../test/api";
import { renderWithProviders } from "../test/render";
import { connectionOut, syncEntry, syncFailure } from "../test/overview";
import { SyncNowButton, SyncResult, useSyncNow } from "./SyncNow";

type Connection = ReturnType<typeof connectionOut>;

/** Sync now for every connection in `connections`, as the Accounts page and
 * the Overview offer it. */
function EveryConnection({ connections }: { connections: Connection[] }) {
  const sync = useSyncNow(null);
  return (
    <>
      <SyncNowButton sync={sync} connections={connections} hint="Syncs every connected account" />
      <SyncResult sync={sync} />
    </>
  );
}

const inAnHour = () => new Date(Date.now() + 3_600_000).toISOString();

describe("Sync now (#1203)", () => {
  it("stays on while any connection has requests left", async () => {
    mockApi({ "POST /connections/sync": ok([syncEntry({ connection_id: "c-1" }), syncEntry({ connection_id: "c-2" })]) });
    const { user } = renderWithProviders(
      <EveryConnection
        connections={[connectionOut({ id: "c-1", next_fetch_at: inAnHour() }), connectionOut({ id: "c-2" })]}
      />,
    );
    const button = screen.getByRole("button", { name: "Sync now" });
    expect(button).not.toHaveAttribute("aria-disabled");
    await user.click(button);
    expect(await screen.findByRole("status")).toHaveTextContent("No new transactions · 2 connections synced");
  });

  it("treats a next request time already past as requests left", () => {
    const past = new Date(Date.now() - 60_000).toISOString();
    renderWithProviders(<EveryConnection connections={[connectionOut({ next_fetch_at: past })]} />);
    expect(screen.getByRole("button", { name: "Sync now" })).not.toHaveAttribute("aria-disabled");
  });

  it("is off when every connection has used the day's requests, and sends nothing", async () => {
    const { user } = renderWithProviders(
      <EveryConnection
        connections={[
          connectionOut({ id: "c-1", next_fetch_at: inAnHour() }),
          connectionOut({ id: "c-2", next_fetch_at: inAnHour() }),
        ]}
      />,
    );
    const button = screen.getByRole("button", { name: "Sync now" });
    expect(button).toHaveAttribute("aria-disabled", "true");
    await user.click(button);
    expect(apiMock.POST).not.toHaveBeenCalled();
  });

  it("counts the new rows of every account a sync reached", async () => {
    mockApi({
      "POST /connections/sync": ok([
        syncEntry({
          accounts: [
            { account_id: "a-1", imported: 2, balance_date: null },
            { account_id: "a-2", imported: 3, balance_date: "2026-11-16" },
          ],
        }),
      ]),
    });
    const { user } = renderWithProviders(<EveryConnection connections={[connectionOut()]} />);
    await user.click(screen.getByRole("button", { name: "Sync now" }));
    expect(await screen.findByRole("status")).toHaveTextContent(/^5 new transactions · 1 connection synced$/);
  });
});

describe("Sync now reads the pages again later (#1203)", () => {
  // The answer comes once the import is done; the matching and
  // categorization passes settle the rows after it.
  afterEach(() => {
    vi.clearAllTimers();
    vi.useRealTimers();
  });

  /** Press Sync now; returns how many times the reads a sync changes have
   * been refreshed so far (counted by the connections list's key). */
  async function press(reply: Parameters<typeof mockApi>[0][string]) {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    mockApi({ "POST /connections/sync": reply });
    const view = renderWithProviders(<EveryConnection connections={[connectionOut()]} />);
    const invalidate = vi.spyOn(view.queryClient, "invalidateQueries");
    const refreshes = () =>
      invalidate.mock.calls.filter(([filters]) => (filters?.queryKey as string[] | undefined)?.[0] === "connections")
        .length;
    await view.user.click(screen.getByRole("button", { name: "Sync now" }));
    await screen.findByRole(typeof reply === "object" && reply.error ? "alert" : "status");
    return { view, refreshes };
  }
  const advance = (ms: number) => act(() => vi.advanceTimersByTimeAsync(ms));
  const withRows = (imported: number) =>
    ok([syncEntry({ imported, accounts: [{ account_id: "a-1", imported, balance_date: null }] })]);

  it("refreshes again 30 seconds, 2 minutes and 5 minutes after a sync that brought rows", async () => {
    const { refreshes } = await press(withRows(2));
    expect(refreshes()).toBe(1);
    await advance(29_000);
    expect(refreshes()).toBe(1);
    await advance(1_000);
    expect(refreshes()).toBe(2);
    await advance(90_000);
    expect(refreshes()).toBe(3);
    await advance(180_000);
    expect(refreshes()).toBe(4);
    await advance(600_000);
    expect(refreshes()).toBe(4);
  });

  it("counts replaced pending rows as something that arrived", async () => {
    const { refreshes } = await press(ok([syncEntry({ voided_pendings: 1 })]));
    await advance(300_000);
    expect(refreshes()).toBe(4);
  });

  it("keeps refreshing after the page that pressed it is gone", async () => {
    const { view, refreshes } = await press(withRows(1));
    view.unmount();
    await advance(300_000);
    expect(refreshes()).toBe(4);
  });

  it("refreshes only at the answer when nothing new arrived", async () => {
    const { refreshes } = await press(withRows(0));
    await advance(600_000);
    expect(refreshes()).toBe(1);
  });

  it("refreshes only at the answer after a failure", async () => {
    const { refreshes } = await press(fail(422, "Bridge rate limit reached (24 fetches/day); try later"));
    await advance(600_000);
    expect(refreshes()).toBe(1);
  });

  it("does not count a connection that failed in a sync of every connection", async () => {
    const { refreshes } = await press(ok([syncFailure("c-1", "simplefin", "the bank is unreachable")]));
    await advance(600_000);
    expect(refreshes()).toBe(1);
  });

  it("lets a second sync that brought rows replace the first one's pending refreshes", async () => {
    const { view, refreshes } = await press(withRows(2));
    await advance(60_000); // the first sync's 30-second refresh has run
    expect(refreshes()).toBe(2);
    await view.user.click(screen.getByRole("button", { name: "Sync now" }));
    await vi.waitFor(() => expect(refreshes()).toBe(3)); // the second answer
    // The second sync's refreshes, 30 s, 2 min and 5 min after it; the
    // first's 2- and 5-minute ones (60 s and 240 s from now) are gone.
    await advance(30_000);
    expect(refreshes()).toBe(4);
    await advance(90_000);
    expect(refreshes()).toBe(5);
    await advance(180_000);
    expect(refreshes()).toBe(6);
    await advance(600_000);
    expect(refreshes()).toBe(6);
  });
});
