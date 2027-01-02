/** The app shell's sidebar and phone drawer (#818). */
import { act, screen, waitFor, within } from "@testing-library/react";
import { useLocation } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { apiMock, fail, mockApi, ok } from "../test/api";
import { accountOut, attentionSummaryOut } from "../test/fixtures";
import { renderWithProviders } from "../test/render";
import { focusTip } from "../test/tooltip";
import { THEME_STORAGE_KEY } from "../lib/theme";
import { AppShell, SIDEBAR_COLLAPSED_GROUPS_KEY } from "./Sidebar";

const ACCOUNTS = [
  accountOut({ id: "a-chk", name: "Everyday Checking", type: "checking", balance: "6730.83" }),
  accountOut({ id: "a-sav", name: "Rainy Day Savings", type: "savings", path: "assets.savings", balance: "1200.00" }),
  accountOut({ id: "a-card", name: "Example Card", type: "credit_card", path: "liabilities.card", balance: "-502.01" }),
  accountOut({ id: "a-loan", name: "Mortgage", type: "loan", path: "liabilities.mortgage", balance: "-306170.00" }),
];

const SESSION = {
  user: { id: "u-1", email: "pat@example.test", display_name: null, role: "admin" },
  scopes: ["read", "write", "admin"],
  purser_version: "2027.1.0",
};

/** The current path and query, to assert where a link or a search lands. */
function Where() {
  const { pathname, search } = useLocation();
  return <output data-testid="where">{pathname + search}</output>;
}

function renderShell(
  route = "/",
  accounts: unknown = ok(ACCOUNTS),
  session = SESSION,
  available: { version: string; url: string } | null = null,
) {
  mockApi({
    "GET /accounts": accounts as ReturnType<typeof ok>,
    "GET /updates": ok({ available }),
  });
  const view = renderWithProviders(
    <AppShell>
      <h1>Page</h1>
      <Where />
    </AppShell>,
    { route },
  );
  // App loads the session before the shell renders; the shell only reads it.
  act(() => view.queryClient.setQueryData(["me"], session));
  return view;
}

/** The desktop sidebar (always rendered; CSS hides it below lg). */
const sidebar = () => screen.getAllByRole("navigation", { name: "Main" })[0];

beforeEach(() => {
  window.localStorage.clear();
  delete document.documentElement.dataset.theme;
});
afterEach(() => window.localStorage.clear());

describe("Sidebar", () => {
  it("lists the sections, then Import, Settings and your account, in order", async () => {
    renderShell();
    await within(sidebar()).findByRole("link", { name: /Everyday Checking/ });
    const sections = within(sidebar())
      .getAllByRole("link")
      .map((l) => l.textContent)
      .filter((t) => !/\$/.test(t ?? ""));
    expect(sections).toEqual([
      "Overview",
      "Needs attention",
      "Transactions",
      "Spending",
      "Bills & income",
      "Budgets",
      "Investments",
      "All accounts",
      "Import",
      "Settings",
      "pat@example.test",
    ]);
    const href = (name: string) => within(sidebar()).getByRole("link", { name }).getAttribute("href");
    expect(href("Overview")).toBe("/");
    expect(href("Needs attention")).toBe("/needs-attention");
    expect(href("Transactions")).toBe("/transactions");
    expect(href("Spending")).toBe("/spending");
    expect(href("Bills & income")).toBe("/schedules");
    expect(href("Investments")).toBe("/investments");
    expect(href("All accounts")).toBe("/accounts");
    expect(href("Import")).toBe("/import");
    expect(href("Settings")).toBe("/settings");
  });

  it("shows release notes in the desktop sidebar", async () => {
    const url = "https://github.com/mlamoure/purser/releases/tag/v2027.2.0";
    renderShell("/", ok(ACCOUNTS), SESSION, { version: "2027.2.0", url });
    const link = await within(sidebar()).findByRole("link", { name: "2027.2.0 available" });
    expect(link).toHaveAttribute("href", url);
    expect(link).toHaveAttribute("target", "_blank");
    expect(link).toHaveAttribute("rel", "noopener noreferrer");
    expect(within(sidebar()).getByText("Purser 2027.1.0")).toBeVisible();
  });

  it("shows only the installed version when no newer release is available", async () => {
    renderShell();
    await waitFor(() => expect(apiMock.GET).toHaveBeenCalledWith("/updates"));
    expect(within(sidebar()).getByText("Purser 2027.1.0")).toBeVisible();
    expect(within(sidebar()).queryByRole("link", { name: /available/ })).not.toBeInTheDocument();
  });

  it("shows members the installed version without reading update status", async () => {
    renderShell("/", ok(ACCOUNTS), {
      ...SESSION,
      scopes: ["read", "write"],
      user: { ...SESSION.user, role: "member" },
    });
    expect(await within(sidebar()).findByText("Purser 2027.1.0")).toBeVisible();
    expect(apiMock.GET).not.toHaveBeenCalledWith("/updates");
    expect(within(sidebar()).queryByRole("link", { name: /available/ })).not.toBeInTheDocument();
  });

  it("marks the current page, exactly for Overview and by prefix for Settings", async () => {
    renderShell("/settings/users");
    const link = (name: string) => within(sidebar()).getByRole("link", { name });
    expect(link("Settings")).toHaveAttribute("aria-current", "page");
    expect(link("Overview")).not.toHaveAttribute("aria-current");
    await within(sidebar()).findByRole("link", { name: /Everyday Checking/ });
  });

  it("carries the Needs attention count, in words for a screen reader, on the link and the Menu button", async () => {
    mockApi({ "GET /attention/summary": ok(attentionSummaryOut({ counts: { late_bills: 3 } })) });
    renderShell();
    const link = await within(sidebar()).findByRole("link", { name: "Needs attention, 3 items" });
    expect(within(link).getByText("3")).toHaveAttribute("aria-hidden", "true");
    expect(screen.getByRole("button", { name: "Menu, 3 items" })).toBeInTheDocument();
  });

  it("lists every account by group with subtotals, negatives in red, the open one current", async () => {
    renderShell("/accounts/a-card");
    const card = await within(sidebar()).findByRole("link", { name: "Example Card, -$502.01" });
    expect(card).toHaveAttribute("href", "/accounts/a-card");
    expect(card).toHaveAttribute("aria-current", "page");
    expect(within(card).getByText("-$502.01")).toHaveClass("text-destructive");
    const checking = within(sidebar()).getByRole("link", { name: "Everyday Checking, $6,730.83" });
    expect(checking).not.toHaveAttribute("aria-current");
    expect(within(checking).getByText("$6,730.83")).not.toHaveClass("text-destructive");
    // Groups in the Dashboard's order, each with its exact subtotal.
    const groups = within(sidebar())
      .getAllByRole("button", { expanded: true })
      .map((b) => b.textContent);
    expect(groups).toEqual(["Banking, $7,930.83", "Credit cards, -$502.01", "Loans, -$306,170.00"]);
    expect(within(sidebar()).getByRole("list", { name: "Banking" }).children).toHaveLength(2);
    // Hidden and closed accounts are never asked for.
    expect(apiMock.GET).toHaveBeenCalledWith("/accounts", {
      params: { query: { include_balances: true, include_hidden: false, include_closed: false } },
    });
  });

  it("lists a group's favorites first, each with its star, a subgroup's too (#1580)", async () => {
    const at = "2026-12-24T12:00:00Z";
    const ira = { type: "brokerage", investment_group: "retirement" } as const;
    renderShell("/", ok([
      ...ACCOUNTS.map((a) => (a.id === "a-sav" ? { ...a, favorite_at: at } : a)),
      accountOut({ id: "i-tax", name: "Example Brokerage", type: "brokerage", investment_group: "brokerage", path: "assets.b", balance: "1.00" }),
      accountOut({ id: "i-1", name: "First IRA", ...ira, path: "assets.i1", balance: "2.00" }),
      accountOut({ id: "i-2", name: "Second IRA", ...ira, path: "assets.i2", balance: "3.00", favorite_at: at }),
    ]));
    await within(sidebar()).findByRole("link", { name: "Favorite, Rainy Day Savings, $1,200.00" });
    const links = (name: string) =>
      within(within(sidebar()).getByRole("list", { name })).getAllByRole("link").map((l) => l.textContent);
    expect(links("Banking")).toEqual(["Favorite, Rainy Day Savings, $1,200.00", "Everyday Checking, $6,730.83"]);
    expect(links("Retirement")).toEqual(["Favorite, Second IRA, $3.00", "First IRA, $2.00"]);
    // Nothing else in the sidebar carries a star, and the subtotal is the same.
    expect(within(sidebar()).getAllByText("Favorite,")).toHaveLength(2);
    expect(within(sidebar()).getByRole("button", { name: "Banking, $7,930.83" })).toBeInTheDocument();
  });

  it("puts investment accounts under Brokerage, Retirement and Other when they span groups (#1343)", async () => {
    const brokerage = { type: "brokerage", investment_kind: "brokerage", investment_group: "brokerage", tax_treatment: "taxable" } as const;
    renderShell("/", ok([
      accountOut({ id: "i-ira", name: "Example IRA", ...brokerage, investment_kind: "traditional_ira",
        investment_group: "retirement", tax_treatment: "tax_deferred", path: "assets.ira", balance: "2000.00" }),
      accountOut({ id: "i-tax", name: "Example Brokerage", ...brokerage, path: "assets.brokerage", balance: "1000.50" }),
      accountOut({ id: "i-hsa", name: "Example HSA", ...brokerage, investment_kind: "hsa", investment_group: "other",
        tax_treatment: "tax_free", path: "assets.hsa", balance: "300.00" }),
    ]));
    const investments = await within(sidebar()).findByRole("list", { name: "Investments" });
    expect(within(sidebar()).getByRole("button", { name: "Investments, $3,300.50" })).toBeInTheDocument();
    const heads = within(investments).getAllByRole("list").map((list) => list.getAttribute("aria-label"));
    expect(heads).toEqual(["Brokerage", "Retirement", "Other"]);
    expect(within(investments).getByText("Retirement").parentElement).toHaveTextContent("Retirement, $2,000.00");
    expect(within(within(investments).getByRole("list", { name: "Retirement" })).getByRole("link"))
      .toHaveAccessibleName("Example IRA, $2,000.00");
  });

  it("keeps one group of investment accounts without sub-headings", async () => {
    renderShell("/", ok([
      accountOut({ id: "i-1", name: "Example Brokerage", type: "brokerage", investment_group: "brokerage", path: "assets.b1" }),
      accountOut({ id: "i-2", name: "Example Stock Plan", type: "brokerage", investment_group: "brokerage", path: "assets.b2" }),
    ]));
    const investments = await within(sidebar()).findByRole("list", { name: "Investments" });
    expect(within(investments).queryAllByRole("list")).toHaveLength(0);
    expect(within(investments).getAllByRole("link")).toHaveLength(2);
  });

  it("says when the accounts could not load, or there are none", async () => {
    const { unmount } = renderShell("/", fail(500, "database unavailable"));
    expect(await within(sidebar()).findByText("Could not load the accounts.")).toBeInTheDocument();
    unmount();
    renderShell("/", ok([]));
    expect(await within(sidebar()).findByText("No accounts yet.")).toBeInTheDocument();
  });

  it("collapses a group and remembers it for the next visit", async () => {
    const { user, unmount } = renderShell();
    const banking = await within(sidebar()).findByRole("button", { name: /^Banking/ });
    await user.click(banking);
    expect(banking).toHaveAttribute("aria-expanded", "false");
    expect(within(sidebar()).queryByRole("link", { name: /Everyday Checking/ })).not.toBeInTheDocument();
    // The subtotal stays in view while folded.
    expect(banking).toHaveTextContent("$7,930.83");
    expect(JSON.parse(window.localStorage.getItem(SIDEBAR_COLLAPSED_GROUPS_KEY) ?? "[]")).toEqual(["banking"]);
    unmount();

    renderShell();
    expect(await within(sidebar()).findByRole("button", { name: /^Banking/ })).toHaveAttribute(
      "aria-expanded",
      "false",
    );
    expect(within(sidebar()).getByRole("button", { name: /^Loans/ })).toHaveAttribute("aria-expanded", "true");
  });

  it("searches every account on Transactions", async () => {
    const { user } = renderShell("/budgets");
    const box = within(sidebar()).getByRole("searchbox", { name: "Search every account" });
    await user.type(box, "payee:coffee  {Enter}");
    expect(screen.getByTestId("where")).toHaveTextContent("/transactions?q=payee%3Acoffee");
    expect(box).toHaveValue("");
    await within(sidebar()).findByRole("link", { name: /Everyday Checking/ });
  });

  it("switches the appearance, applies it to the page and remembers it", async () => {
    const { user, unmount } = renderShell();
    const group = within(sidebar()).getByRole("group", { name: "Appearance" });
    expect(within(group).getByRole("button", { name: "System" })).toHaveAttribute("aria-pressed", "true");

    await user.click(within(group).getByRole("button", { name: "Dark" }));
    expect(document.documentElement.dataset.theme).toBe("dark");
    expect(window.localStorage.getItem(THEME_STORAGE_KEY)).toBe("dark");
    expect(within(group).getByRole("button", { name: "Dark" })).toHaveAttribute("aria-pressed", "true");
    unmount();

    // A later visit opens on the stored choice.
    renderShell();
    const again = within(sidebar()).getByRole("group", { name: "Appearance" });
    expect(within(again).getByRole("button", { name: "Dark" })).toHaveAttribute("aria-pressed", "true");
    await user.click(within(again).getByRole("button", { name: "Light" }));
    expect(document.documentElement.dataset.theme).toBe("light");
    expect(window.localStorage.getItem(THEME_STORAGE_KEY)).toBe("light");
    await within(sidebar()).findByRole("link", { name: /Everyday Checking/ });
  });

  it("shows the signed-in email and logs out", async () => {
    mockApi({ "POST /auth/logout": ok(null) });
    const { user } = renderShell();
    const email = await within(sidebar()).findByRole("link", { name: "pat@example.test" });
    expect(email).toHaveAttribute("href", "/settings/account");
    // Cut off when long, it shows whole in a Hint that Tab reaches (#1114),
    // with what the link opens (#1556).
    expect(await focusTip(email)).toHaveTextContent("Your account: pat@example.test");
    await user.click(within(sidebar()).getByRole("button", { name: "Log out" }));
    await waitFor(() => expect(apiMock.POST).toHaveBeenCalledWith("/auth/logout"));
  });
});

describe("Phone drawer", () => {
  beforeEach(() => {
    // jsdom's 1024px viewport matches the desktop breakpoint by default.
    const matches = vi.spyOn(window.MediaQueryList.prototype, "matches", "get").mockReturnValue(false);
    return () => {
      matches.mockRestore();
    };
  });

  it("shows the installed version and release notes in the menu", async () => {
    const { user } = renderShell("/", ok(ACCOUNTS), SESSION, {
      version: "2027.2.0",
      url: "https://github.com/mlamoure/purser/releases/tag/v2027.2.0",
    });
    await user.click(screen.getByRole("button", { name: "Menu" }));
    const menu = screen.getByRole("dialog", { name: "Menu" });
    expect(within(menu).getByText("Purser 2027.1.0")).toBeVisible();
    expect(await within(menu).findByRole("link", { name: "2027.2.0 available" })).toBeVisible();
  });

  it("opens as a modal dialog with focus inside, and Escape returns focus to Menu", async () => {
    const { user } = renderShell();
    const menu = screen.getByRole("button", { name: "Menu" });
    expect(menu).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();

    await user.click(menu);
    const dialog = screen.getByRole("dialog", { name: "Menu" });
    expect(dialog).toHaveAttribute("aria-modal", "true");
    expect(menu).toHaveAttribute("aria-expanded", "true");
    expect(menu).toHaveAttribute("aria-controls", dialog.id);
    expect(within(dialog).getByRole("button", { name: "Close menu" })).toHaveFocus();
    // The whole sidebar is in it, and the page behind is inert.
    expect(within(dialog).getByRole("navigation", { name: "Main" })).toBeInTheDocument();
    expect(await within(dialog).findByRole("link", { name: /Everyday Checking/ })).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Page", hidden: true }).closest("[inert]")).not.toBeNull();

    await user.keyboard("{Escape}");
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(menu).toHaveAttribute("aria-expanded", "false");
    expect(menu).toHaveFocus();
    expect(screen.getByRole("heading", { name: "Page" }).closest("[inert]")).toBeNull();
  });

  it("keeps Tab inside the drawer", async () => {
    const { user } = renderShell();
    await user.click(screen.getByRole("button", { name: "Menu" }));
    const dialog = screen.getByRole("dialog", { name: "Menu" });
    await within(dialog).findByRole("link", { name: /Everyday Checking/ });
    const close = within(dialog).getByRole("button", { name: "Close menu" });
    await user.tab({ shift: true });
    expect(within(dialog).getByRole("button", { name: "Log out" })).toHaveFocus();
    await user.tab();
    expect(close).toHaveFocus();
  });

  it("closes on a click outside and on its Close button", async () => {
    const { user } = renderShell();
    await user.click(screen.getByRole("button", { name: "Menu" }));
    await user.click(screen.getByTestId("drawer-backdrop"));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Menu" }));
    await user.click(screen.getByRole("button", { name: "Close menu" }));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Menu" })).toHaveFocus();
  });

  it("closes when a link is chosen or a search is sent", async () => {
    const { user } = renderShell();
    await user.click(screen.getByRole("button", { name: "Menu" }));
    let dialog = screen.getByRole("dialog", { name: "Menu" });
    await user.click(await within(dialog).findByRole("link", { name: /Everyday Checking/ }));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(screen.getByTestId("where")).toHaveTextContent("/accounts/a-chk");

    await user.click(screen.getByRole("button", { name: "Menu" }));
    dialog = screen.getByRole("dialog", { name: "Menu" });
    await user.type(within(dialog).getByRole("searchbox", { name: "Search every account" }), "rent{Enter}");
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(screen.getByTestId("where")).toHaveTextContent("/transactions?q=rent");
  });
});
