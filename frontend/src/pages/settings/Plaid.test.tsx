/** The Plaid card (#688): keys that are never shown again, the Item count as
 * an estimate, a confirmation before any link is created, the waiting state
 * and its polling, repair, and removal with its billing words. Synthetic
 * institutions only. */
import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { components } from "../../api/schema";
import { apiMock, fail, mockApi, ok } from "../../test/api";
import { plaidStatusOut } from "../../test/fixtures";
import { renderWithProviders } from "../../test/render";
import { PlaidCard, POLL_MS } from "./Plaid";

type PlaidItem = components["schemas"]["PlaidItemOut"];
type PlaidSession = components["schemas"]["PlaidSessionOut"];

const ITEM: PlaidItem = {
  connection_id: "11111111-1111-4111-8111-111111111111",
  institution: "Example Brokerage",
  environment: "sandbox",
  products: ["investments"],
  billed_products: ["investments"],
  consent_expires_at: null,
  linked_at: "2026-11-01T12:00:00Z",
  status: "active",
};

const configured = (over: Parameters<typeof plaidStatusOut>[0] = {}) =>
  plaidStatusOut({
    configured: true,
    client_id_set: true,
    secret_set: true,
    environment: "sandbox",
    ...over,
  });

const LINK_URL = "https://hosted.plaid.example/link/synthetic-session";

const session = (over: Partial<PlaidSession> = {}): PlaidSession => ({
  id: "22222222-2222-4222-8222-222222222222",
  purpose: "new",
  connection_id: null,
  environment: "sandbox",
  state: "waiting",
  institution: null,
  accounts: null,
  outcome: null,
  expires_at: "2026-11-17T12:30:00Z",
  created_at: "2026-11-17T12:00:00Z",
  finished_at: null,
  url: LINK_URL,
  ...over,
});

const posts = (path: string) => apiMock.POST.mock.calls.filter(([p]) => p === path);
const gets = (path: string) => apiMock.GET.mock.calls.filter(([p]) => p === path);

afterEach(() => {
  vi.useRealTimers();
});

describe("Plaid keys", () => {
  it("saves the keys through PUT and never shows them again", async () => {
    mockApi({
      "GET /plaid": ok(plaidStatusOut()),
      "PUT /plaid/keys": ok(configured({ environment: "production" })),
    });
    const { user } = renderWithProviders(<PlaidCard />);
    expect(await screen.findByText("No Plaid keys saved.")).toBeInTheDocument();
    expect(screen.getByText(/SimpleFIN stays your default bank feed/)).toBeInTheDocument();
    // Nothing to test or remove before keys exist; no link either.
    expect(screen.queryByRole("button", { name: "Test these keys" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Link a brokerage through Plaid" })).not.toBeInTheDocument();

    const clientId = screen.getByLabelText("Client ID");
    const secret = screen.getByLabelText("Secret");
    expect(clientId).toHaveAttribute("type", "password");
    expect(secret).toHaveAttribute("type", "password");
    await user.type(clientId, "synthetic-client-id");
    await user.type(secret, "synthetic-secret-value");
    await user.selectOptions(screen.getByLabelText("Environment"), "production");
    await user.click(screen.getByRole("button", { name: "Save Plaid keys" }));

    expect(apiMock.PUT).toHaveBeenCalledWith("/plaid/keys", {
      body: { client_id: "synthetic-client-id", secret: "synthetic-secret-value", environment: "production" },
    });
    expect(await screen.findByText("Keys saved.")).toBeInTheDocument();
    expect(screen.getByText(/Plaid keys for Production are saved/)).toBeInTheDocument();
    expect(screen.getByLabelText("Client ID")).toHaveValue("");
    expect(screen.getByLabelText("Secret")).toHaveValue("");
    expect(screen.queryByDisplayValue("synthetic-secret-value")).not.toBeInTheDocument();
    expect(document.body.textContent).not.toContain("synthetic-secret-value");
    expect(document.body.textContent).not.toContain("synthetic-client-id");
  });

  it("tests the saved keys, removes them only while nothing is linked, and shows a conflict", async () => {
    mockApi({
      "GET /plaid": ok(configured()),
      "POST /plaid/keys/test": ok({ ok: false, environment: "sandbox", error_code: "INVALID_API_KEYS" }),
      "PUT /plaid/keys": fail(409, "Remove the Plaid links before changing the environment."),
    });
    const { user } = renderWithProviders(<PlaidCard />);
    await user.click(await screen.findByRole("button", { name: "Test these keys" }));
    expect(await screen.findByText("Plaid refused these keys in Sandbox (INVALID_API_KEYS).")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Remove keys" })).toBeInTheDocument();

    await user.type(screen.getByLabelText("Client ID"), "synthetic-client-id");
    await user.type(screen.getByLabelText("Secret"), "synthetic-secret-value");
    await user.click(screen.getByRole("button", { name: "Save Plaid keys" }));
    expect(await screen.findByText("Remove the Plaid links before changing the environment.")).toBeInTheDocument();
  });

  it("offers no Remove keys while a link exists", async () => {
    mockApi({ "GET /plaid": ok(configured({ items: [ITEM] })) });
    renderWithProviders(<PlaidCard />);
    expect(await screen.findByRole("button", { name: "Test these keys" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Remove keys" })).not.toBeInTheDocument();
  });
});

describe("Plaid Item estimate", () => {
  it("labels the count an estimate, points at the Plaid Dashboard and never says how many are left", async () => {
    mockApi({
      "GET /plaid": ok(configured({ counts: { linked: 3, active: 2, unexchanged: 2 } })),
    });
    renderWithProviders(<PlaidCard />);
    expect(
      await screen.findByText(/Purser has linked 3 Plaid Items in Sandbox \(an estimate: every link you start/),
    ).toBeInTheDocument();
    expect(screen.getByText(/removing one does not give it back/)).toBeInTheDocument();
    expect(
      screen.getByText(
        "2 link sessions ended without finishing after you reached your bank; each may have used an Item.",
      ),
    ).toBeInTheDocument();
    const dashboard = screen.getByRole("link", { name: "Plaid Dashboard" });
    expect(dashboard).toHaveAttribute("href", "https://dashboard.plaid.com/");
    expect(dashboard).toHaveAttribute("target", "_blank");
    expect(dashboard).toHaveAttribute("rel", "noopener noreferrer");
    expect(document.body.textContent).not.toMatch(/\bleft\b|remaining/i);
  });

  it("leaves out the unfinished sessions line when there are none", async () => {
    mockApi({ "GET /plaid": ok(configured({ counts: { linked: 1, active: 1, unexchanged: 0 } })) });
    renderWithProviders(<PlaidCard />);
    expect(await screen.findByText(/Purser has linked 1 Plaid Item in Sandbox/)).toBeInTheDocument();
    expect(screen.queryByText(/ended without finishing/)).not.toBeInTheDocument();
  });
});

describe("Linking a brokerage through Plaid", () => {
  it("asks first, listing what is already linked with Repair, and creates nothing until confirmed", async () => {
    mockApi({
      "GET /plaid": ok(configured({ items: [ITEM] })),
      "POST /plaid/links": ok(session(), 201),
      "POST /plaid/links/{session_id}/poll": ok(session()),
    });
    const { user } = renderWithProviders(<PlaidCard />);
    await user.click(await screen.findByRole("button", { name: "Link a brokerage through Plaid" }));

    const confirm = screen.getByRole("region", { name: "Before you link" });
    expect(
      within(confirm).getByText("Already linked? Repair it instead: linking it again uses another Item."),
    ).toBeInTheDocument();
    expect(within(confirm).getByText("Example Brokerage")).toBeInTheDocument();
    expect(within(confirm).getByRole("button", { name: "Repair Example Brokerage" })).toBeInTheDocument();
    expect(within(confirm).getByText(/can use one of your Plaid Items for good/)).toBeInTheDocument();
    const start = within(confirm).getByRole("button", { name: "Start the link" });
    expect(start).toBeDisabled();
    expect(posts("/plaid/links")).toHaveLength(0);

    await user.click(within(confirm).getByRole("checkbox"));
    expect(posts("/plaid/links")).toHaveLength(0);
    await user.click(start);
    expect(apiMock.POST).toHaveBeenCalledWith("/plaid/links", { body: { purpose: "new", confirm: true } });
    expect(await screen.findByRole("link", { name: "Open Plaid" })).toBeInTheDocument();
  });

  it("shows Open Plaid while the link waits and checks it until it is linked", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    let checks = 0;
    mockApi({
      "GET /plaid": ok(configured()),
      "POST /plaid/links": ok(session(), 201),
      "POST /plaid/links/{session_id}/poll": () => {
        checks += 1;
        return ok(
          checks < 2
            ? session()
            : session({
                state: "linked",
                institution: "Example Brokerage",
                accounts: 2,
                connection_id: ITEM.connection_id,
                finished_at: "2026-11-17T12:05:00Z",
                url: null,
              }),
        );
      },
    });
    const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
    const view = renderWithProviders(<PlaidCard />);
    await user.click(await screen.findByRole("button", { name: "Link a brokerage through Plaid" }));
    await user.click(screen.getByRole("checkbox"));
    await user.click(screen.getByRole("button", { name: "Start the link" }));

    const open = await screen.findByRole("link", { name: "Open Plaid" });
    expect(open).toHaveAttribute("href", LINK_URL);
    expect(open).toHaveAttribute("target", "_blank");
    expect(open).toHaveAttribute("rel", "noopener noreferrer");
    expect(screen.getByText(/Purser never sees your password/)).toBeInTheDocument();
    expect(screen.getByText(/The link works until/)).toBeInTheDocument();
    // The address stays in the component: no query in the cache holds it.
    expect(JSON.stringify(view.queryClient.getQueryCache().getAll().map((q) => q.state.data))).not.toContain(
      LINK_URL,
    );
    const statusReads = gets("/plaid").length;

    await act(() => vi.advanceTimersByTimeAsync(POLL_MS));
    await waitFor(() => expect(checks).toBe(1));
    expect(screen.getByRole("link", { name: "Open Plaid" })).toBeInTheDocument();

    await act(() => vi.advanceTimersByTimeAsync(POLL_MS));
    expect(
      await screen.findByText("Linked Example Brokerage: its accounts are below, ready to map."),
    ).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "Open Plaid" })).not.toBeInTheDocument();
    // The status refreshes once the link ends, and the checks stop.
    await waitFor(() => expect(gets("/plaid").length).toBeGreaterThan(statusReads));
    await act(() => vi.advanceTimersByTimeAsync(POLL_MS * 3));
    expect(checks).toBe(2);
  });

  it.each([
    ["duplicate", "Example Brokerage is already linked: use Repair on it instead."],
    ["expired", "The link expired before it finished. Start a new one when you are ready."],
    ["exited", "The link was closed before it finished. Nothing was linked."],
  ])("says what a %s link means", async (state, words) => {
    mockApi({
      "GET /plaid": ok(configured()),
      "POST /plaid/links": ok(session({ state, institution: "Example Brokerage", url: null }), 201),
    });
    const { user } = renderWithProviders(<PlaidCard />);
    await user.click(await screen.findByRole("button", { name: "Link a brokerage through Plaid" }));
    await user.click(screen.getByRole("checkbox"));
    await user.click(screen.getByRole("button", { name: "Start the link" }));
    expect(await screen.findByText(words)).toBeInTheDocument();
  });

  it("shows a failed link's outcome code and a conflict from the server", async () => {
    mockApi({
      "GET /plaid": ok(configured()),
      "POST /plaid/links": fail(409, "A new link is already waiting."),
    });
    const { user } = renderWithProviders(<PlaidCard />);
    await user.click(await screen.findByRole("button", { name: "Link a brokerage through Plaid" }));
    await user.click(screen.getByRole("checkbox"));
    await user.click(screen.getByRole("button", { name: "Start the link" }));
    expect(await screen.findByText("A new link is already waiting.")).toBeInTheDocument();

    mockApi({
      "POST /plaid/links": ok(session({ state: "failed", outcome: "INSTITUTION_DOWN", url: null }), 201),
    });
    await user.click(screen.getByRole("button", { name: "Start the link" }));
    expect(await screen.findByText("The link failed (INSTITUTION_DOWN).")).toBeInTheDocument();
  });
});

describe("A linked Plaid Item", () => {
  it("shows what Plaid bills for and repairs the same Item", async () => {
    mockApi({
      "GET /plaid": ok(configured({ items: [{ ...ITEM, consent_expires_at: "2027-05-01T00:00:00Z" }] })),
      "POST /plaid/links": ok(session({ purpose: "repair", connection_id: ITEM.connection_id }), 201),
      "POST /plaid/links/{session_id}/poll": ok(session({ purpose: "repair", connection_id: ITEM.connection_id })),
    });
    const { user } = renderWithProviders(<PlaidCard />);
    const item = await screen.findByRole("group", { name: "Example Brokerage" });
    expect(within(item).getByText(/Plaid bills for investments\./)).toBeInTheDocument();
    expect(within(item).getByText(/Consent expires May 1, 2027\./)).toBeInTheDocument();

    await user.click(within(item).getByRole("button", { name: "Repair Example Brokerage" }));
    expect(apiMock.POST).toHaveBeenCalledWith("/plaid/links", {
      body: { purpose: "repair", connection_id: ITEM.connection_id },
    });
    expect(await within(item).findByRole("link", { name: "Open Plaid" })).toHaveAttribute("href", LINK_URL);
  });

  it("rotates the access token", async () => {
    mockApi({
      "GET /plaid": ok(configured({ items: [ITEM] })),
      "POST /plaid/connections/{connection_id}/rotate-token": ok(ITEM),
    });
    const { user } = renderWithProviders(<PlaidCard />);
    await user.click(await screen.findByRole("button", { name: "Rotate access token" }));
    expect(apiMock.POST).toHaveBeenCalledWith("/plaid/connections/{connection_id}/rotate-token", {
      params: { path: { connection_id: ITEM.connection_id } },
    });
    expect(await screen.findByText("A new access token is in place.")).toBeInTheDocument();
  });

  it("removes it from Plaid only after the confirmation that explains billing", async () => {
    let removed = false;
    mockApi({
      "GET /plaid": () => ok(configured({ items: removed ? [] : [ITEM] })),
      "POST /plaid/connections/{connection_id}/remove": () => {
        removed = true;
        return ok({ connection_id: ITEM.connection_id, plaid: "removed", unmapped_accounts: ["Example Brokerage IRA"] });
      },
    });
    const { user } = renderWithProviders(<PlaidCard />);
    const item = await screen.findByRole("group", { name: "Example Brokerage" });
    await user.click(within(item).getByRole("button", { name: "Remove from Plaid" }));
    expect(posts("/plaid/connections/{connection_id}/remove")).toHaveLength(0);

    const confirm = within(item).getByRole("group", { name: "Remove Example Brokerage from Plaid" });
    expect(
      within(confirm).getByText(
        "On a paid plan, removing is the only way to stop this Item's Plaid subscription. On a Trial plan it does not give the Item back. Its accounts keep their history and stop syncing.",
      ),
    ).toBeInTheDocument();
    const button = within(confirm).getByRole("button", { name: "Remove from Plaid" });
    expect(button).toBeDisabled();
    await user.click(within(confirm).getByRole("checkbox", { name: "Remove Example Brokerage from Plaid" }));
    await user.click(button);

    expect(apiMock.POST).toHaveBeenCalledWith("/plaid/connections/{connection_id}/remove", {
      params: { path: { connection_id: ITEM.connection_id } },
      body: { confirm: true },
    });
    expect(await screen.findByText(/Removed Example Brokerage from Plaid\./)).toBeInTheDocument();
    expect(screen.getByText(/no longer sync: Example Brokerage IRA\./)).toBeInTheDocument();
    await waitFor(() => expect(screen.queryByRole("group", { name: "Example Brokerage" })).not.toBeInTheDocument());
  });
});
