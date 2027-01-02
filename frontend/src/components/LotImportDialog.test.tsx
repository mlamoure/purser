import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, screen, waitFor, within } from "@testing-library/react";
import type { components } from "../api/schema";
import { apiMock, fail, mockApi, ok, type CallInit } from "../test/api";
import { renderWithProviders } from "../test/render";
import { LOT_IMPORT_KEY, LotImportDialog } from "./LotImportDialog";

type CaptureOut = components["schemas"]["CaptureOut"];
type SymbolPlan = components["schemas"]["SymbolPlanOut"];

let restore: () => void;

beforeEach(() => {
  window.localStorage.clear();
  // jsdom has the dialog element, with no top-layer methods.
  const prototype = HTMLDialogElement.prototype;
  Object.defineProperties(prototype, {
    showModal: { configurable: true, value(this: HTMLDialogElement) { this.open = true; } },
    close: { configurable: true, value(this: HTMLDialogElement) { this.open = false; } },
  });
  restore = () => {
    Reflect.deleteProperty(prototype, "showModal");
    Reflect.deleteProperty(prototype, "close");
  };
});

afterEach(() => {
  cleanup();
  restore();
});

/** Synthetic files only: made-up symbols, dates and amounts. */
const KNOWN = "Symbol,Date Acquired,Quantity,Total Cost\nSYNTH,01/02/2025,10,$100.00\n";
const UNKNOWN = "Fund,Bought,Held,Paid,Date Sold\nSYNTH,01/02/2025,10,$100.00,\n";
const ONE_HOLDING = "Date Acquired,Quantity,Total Cost\n01/02/2025,10,$100.00\n";

const plan = (symbol: string, over: Partial<SymbolPlan> = {}): SymbolPlan => ({
  symbol, position_id: null, stale: false, latest_capture_as_of: null,
  changes: [], conflicts: [], unchanged: 0, skipped_zero: 0, not_in_capture: 0, target_quantity: null,
  ...over,
});

const capture = (over: Partial<CaptureOut> = {}): CaptureOut => ({
  dry_run: true, applied: false, retry: false, repeat_of: null, plan_hash: "h1", capture_id: null, as_of: "2026-11-17",
  conflicts: 0, skipped_symbols: [], created_lots: [],
  symbols: [plan("SYNTH", {
    changes: [
      { kind: "open_position", row: null, lot_id: null, quantity: null, message: null },
      { kind: "new_lot", row: 0, lot_id: null, quantity: "10", message: null },
      { kind: "new_lot", row: 1, lot_id: null, quantity: "5", message: null },
      { kind: "closed_record", row: 0, lot_id: null, quantity: "2", message: null },
      { kind: "fill_basis", row: 2, lot_id: "l-1", quantity: null, message: null },
      { kind: "recount", row: null, lot_id: null, quantity: "17.5", message: null },
    ],
    unchanged: 3,
  })],
  ...over,
});

const imports = () =>
  apiMock.POST.mock.calls
    .filter(([path]) => path === "/accounts/{account_id}/lot-imports")
    .map(([, init]) => init as CallInit);
const bodies = () => imports().map((init) => init.body as Record<string, unknown>);

function open(accountId = "a-1", onClose = vi.fn()) {
  const view = renderWithProviders(<LotImportDialog accountId={accountId} onClose={onClose} />);
  return { ...view, onClose };
}

async function pick(user: ReturnType<typeof open>["user"], text: string, name = "lots.csv") {
  await user.upload(screen.getByLabelText("File"), new File([text], name, { type: "text/csv" }));
}

describe("Import lots (#625, #1324 E2)", () => {
  it("previews the file's text with the server's figures, then commits on its plan hash", async () => {
    mockApi({
      "POST /accounts/{account_id}/lot-imports": (init) => (init.body as { dry_run: boolean }).dry_run
        ? ok(capture())
        : ok(capture({ dry_run: false, applied: true, capture_id: "c-1", created_lots: ["l-2", "l-3"] })),
    });
    const { user, queryClient, onClose } = open();
    const invalidate = vi.spyOn(queryClient, "invalidateQueries");
    const dialog = screen.getByRole("dialog", { name: "Import lots" });
    await pick(user, KNOWN);
    const table = await within(dialog).findByRole("table", { name: "Preview" });
    expect(within(dialog).getByRole("status")).toHaveTextContent("Lots as of Nov 17, 2026");
    expect(within(dialog).getByText("SYNTH: shares set to 17.5")).toBeVisible();
    const row = within(table).getByRole("row", { name: /SYNTH/ });
    expect(within(row).getByRole("rowheader", { name: "SYNTH" })).toBeInTheDocument();
    expect(within(row).getAllByRole("cell").map((cell) => cell.textContent)).toEqual(["2", "1", "1", "3", "0"]);
    expect(bodies()).toEqual([{
      content: KNOWN, basis_policy: "keep", dry_run: true, skip_conflicts: false,
    }]);
    expect(imports()[0].params).toEqual({ path: { account_id: "a-1" } });
    await user.click(within(dialog).getByRole("button", { name: "Import" }));
    expect(await within(dialog).findByRole("status")).toHaveTextContent("Imported: 2 new lots and 1 closed lot, as of Nov 17, 2026.");
    expect(bodies()[1]).toEqual({
      content: KNOWN, basis_policy: "keep", dry_run: false, expect_hash: "h1", skip_conflicts: false,
    });
    expect(invalidate.mock.calls.map(([filters]) => filters?.queryKey)).toEqual(
      expect.arrayContaining([["holdings-portfolio"], ["positions"], ["position-lots"]]),
    );
    expect(onClose).not.toHaveBeenCalled();
    await user.click(within(dialog).getByRole("button", { name: "Done" }));
    expect(onClose).toHaveBeenCalled();
  });

  it("maps the columns not found over the ones found, and remembers the person's choices per account", async () => {
    mockApi({
      "POST /accounts/{account_id}/lot-imports": (init) => (init.body as { column_map?: unknown }).column_map
        ? ok(capture())
        : fail(422, {
          code: "columns_not_found", message: "no column found for symbol, acquired_on, quantity",
          row: null, column: null, missing: ["symbol", "acquired_on", "quantity"],
          columns: ["Fund", "Bought", "Held", "Paid", "Date Sold"], detected: { sold_on: "Date Sold" },
        }),
    });
    const first = open("a-1");
    const { user } = first;
    await pick(user, UNKNOWN);
    const form = await screen.findByRole("group", { name: "Columns" });
    expect(form).toHaveTextContent("Choose the columns for Symbol, Acquired and Shares.");
    // The column the server found is chosen already, and stays out of the map.
    expect(within(form).getByLabelText("Sold")).toHaveValue("Date Sold");
    const preview = within(form).getByRole("button", { name: "Preview" });
    expect(preview).toBeDisabled();
    await user.selectOptions(within(form).getByLabelText("Symbol"), "Fund");
    await user.selectOptions(within(form).getByLabelText("Acquired"), "Bought");
    await user.selectOptions(within(form).getByLabelText("Shares"), "Held");
    await user.selectOptions(within(form).getByLabelText("Total cost"), "Paid");
    await user.click(preview);
    await screen.findByRole("table", { name: "Preview" });
    const mapped = { symbol: "Fund", acquired_on: "Bought", quantity: "Held", cost_basis: "Paid" };
    expect(bodies().at(-1)?.column_map).toEqual(mapped);
    expect(JSON.parse(window.localStorage.getItem(`${LOT_IMPORT_KEY}.a-1`) ?? "{}")).toEqual({
      column_map: mapped,
    });
    await user.click(screen.getByRole("button", { name: "Change columns" }));
    const changing = within(screen.getByRole("group", { name: "Columns" }));
    expect(changing.getByLabelText("Total cost")).toHaveValue("Paid");
    expect(changing.getByLabelText("Sold")).toHaveValue("Date Sold");
    first.unmount();

    // The same account starts from its remembered mapping; another does not.
    const again = open("a-1");
    await pick(again.user, UNKNOWN);
    const remembered = await screen.findByRole("group", { name: "Columns" });
    expect(within(remembered).getByLabelText("Acquired")).toHaveValue("Bought");
    expect(within(remembered).getByRole("button", { name: "Preview" })).toBeEnabled();
    again.unmount();
    const other = open("a-2");
    await pick(other.user, UNKNOWN);
    const blank = await screen.findByRole("group", { name: "Columns" });
    expect(within(blank).getByLabelText("Acquired")).toHaveValue("");
  });

  it("asks which of two columns of one name holds a field", async () => {
    mockApi({
      "POST /accounts/{account_id}/lot-imports": (init) => (init.body as { column_map?: unknown }).column_map
        ? ok(capture())
        : fail(422, {
          code: "columns_not_found", message: "2 columns are named 'Quantity': choose the one for quantity",
          row: null, column: null, missing: ["quantity"], columns: ["Symbol", "Date Acquired", "Quantity", "Quantity"],
          detected: { symbol: "Symbol", acquired_on: "Date Acquired" },
        }),
    });
    const { user } = open();
    await pick(user, KNOWN);
    const form = await screen.findByRole("group", { name: "Columns" });
    expect(form).toHaveTextContent("Choose the columns for Shares.");
    expect(within(form).getByLabelText("Symbol")).toHaveValue("Symbol");
    expect(within(form).getByRole("button", { name: "Preview" })).toBeDisabled();
    await user.selectOptions(within(form).getByLabelText("Shares"), "Quantity");
    await user.click(within(form).getByRole("button", { name: "Preview" }));
    await screen.findByRole("table", { name: "Preview" });
    expect(bodies().at(-1)?.column_map).toEqual({ quantity: "Quantity" });
  });

  it("asks for the symbol when a file of one holding has no symbol column", async () => {
    mockApi({
      "POST /accounts/{account_id}/lot-imports": (init) => (init.body as { symbol?: string }).symbol
        ? ok(capture())
        : fail(422, {
          code: "columns_not_found", message: "no column for symbol", row: null, column: null,
          missing: ["symbol"], columns: ["Date Acquired", "Quantity", "Total Cost"],
        }),
    });
    const { user } = open();
    await pick(user, ONE_HOLDING);
    const symbol = await screen.findByLabelText("Symbol");
    expect(screen.queryByLabelText("Acquired")).not.toBeInTheDocument();
    await user.type(symbol, "synth");
    await user.click(screen.getByRole("button", { name: "Preview" }));
    await screen.findByRole("table", { name: "Preview" });
    expect(bodies().at(-1)).toMatchObject({ symbol: "SYNTH" });
    expect(bodies().at(-1)).not.toHaveProperty("column_map");
  });

  it("offers the holding it was opened from as the symbol of a one-holding file", async () => {
    mockApi({
      "POST /accounts/{account_id}/lot-imports": (init) => (init.body as { symbol?: string }).symbol
        ? ok(capture())
        : fail(422, {
          code: "columns_not_found", message: "no column for symbol", row: null, column: null,
          missing: ["symbol"], columns: ["Date Acquired", "Quantity", "Total Cost"],
        }),
    });
    const { user } = renderWithProviders(<LotImportDialog accountId="a-1" symbol="FUNDX" onClose={vi.fn()} />);
    await pick(user, ONE_HOLDING);
    expect(bodies()[0]).not.toHaveProperty("symbol");
    expect(await screen.findByLabelText("Symbol")).toHaveValue("FUNDX");
    await user.click(screen.getByRole("button", { name: "Preview" }));
    await screen.findByRole("table", { name: "Preview" });
    expect(bodies().at(-1)).toMatchObject({ symbol: "FUNDX" });
  });

  it("offers that symbol when a one-holding file also needs its columns mapped", async () => {
    mockApi({
      "POST /accounts/{account_id}/lot-imports": (init) => (init.body as { column_map?: unknown }).column_map
        ? ok(capture())
        : fail(422, {
          code: "columns_not_found", missing: ["symbol", "acquired_on", "quantity"],
          columns: ["Bought", "Held", "Total Cost"], detected: { cost_basis: "Total Cost" },
        }),
    });
    const { user } = renderWithProviders(<LotImportDialog accountId="a-1" symbol="FUNDX" onClose={vi.fn()} />);
    await pick(user, "Bought,Held,Total Cost\n2025-01-02,10,100.00\n");
    expect(await screen.findByLabelText("One symbol")).toHaveValue("FUNDX");
    await user.selectOptions(screen.getByLabelText("Acquired"), "Bought");
    await user.selectOptions(screen.getByLabelText("Shares"), "Held");
    await user.click(screen.getByRole("button", { name: "Preview" }));
    await screen.findByRole("table", { name: "Preview" });
    expect(bodies().at(-1)).toMatchObject({
      symbol: "FUNDX", column_map: { acquired_on: "Bought", quantity: "Held" },
    });
  });

  it("names the row and column of a cell it could not read, and offers no import", async () => {
    mockApi({
      "POST /accounts/{account_id}/lot-imports": fail(422, {
        code: "unreadable_file", message: "row 2, column 'Date Acquired': cannot read date 'someday'",
        row: 2, column: "Date Acquired", missing: [], columns: [],
      }),
    });
    const { user } = open();
    await pick(user, KNOWN);
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Row 2, Date Acquired");
    expect(alert).toHaveTextContent("cannot read date 'someday'");
    expect(screen.queryByRole("button", { name: "Import" })).not.toBeInTheDocument();
  });

  it("shows what it refuses, and imports the rest on request", async () => {
    const fundX = plan("FUNDX", {
      conflicts: [
        { kind: "basis_differs", row: 0, lot_id: "l-9", quantity: null, message: "the lot of 2025-01-02 has another cost" },
        { kind: "ambiguous_identity", row: 1, lot_id: null, quantity: null, message: null },
      ],
    });
    const fundY = plan("FUNDY", {
      conflicts: [
        { kind: "insufficient_unallocated", row: 0, lot_id: null, quantity: null, message: "more shares than the feed holds" },
      ],
    });
    mockApi({
      "POST /accounts/{account_id}/lot-imports": (init) => (init.body as { dry_run: boolean }).dry_run
        ? ok(capture({ conflicts: 3, symbols: [...capture().symbols, fundX, fundY] }))
        : ok(capture({ dry_run: false, applied: true, capture_id: "c-1", created_lots: ["l-2"], skipped_symbols: ["FUNDX", "FUNDY"] })),
    });
    const { user } = open();
    await pick(user, KNOWN);
    const table = await screen.findByRole("table", { name: "Preview" });
    const fundXHeader = within(table).getByRole("rowheader", { name: "FUNDX" });
    expect(fundXHeader.closest("tr")).toHaveTextContent(/FUNDX0000\s*2$/);
    expect(fundXHeader).toHaveAccessibleDescription("the lot of 2025-01-02 has another cost ambiguous_identity");
    expect(fundXHeader.closest("tr")?.nextElementSibling).toHaveTextContent("the lot of 2025-01-02 has another cost");
    expect(within(table).getByRole("rowheader", { name: "FUNDY" }))
      .toHaveAccessibleDescription("more shares than the feed holds");
    expect(within(table).getByRole("rowheader", { name: "SYNTH" })).not.toHaveAccessibleDescription();
    expect(screen.queryByRole("button", { name: "Import" })).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Import the rest" }));
    expect(await screen.findByRole("status")).toHaveTextContent("Imported: 1 new lot and 1 closed lot, as of Nov 17, 2026. Skipped FUNDX, FUNDY.");
    expect(bodies().at(-1)).toMatchObject({ dry_run: false, expect_hash: "h1", skip_conflicts: true });
  });

  it("offers nothing to import when every holding is refused", async () => {
    const refused = plan("FUNDX", {
      conflicts: [{ kind: "insufficient_unallocated", row: 0, lot_id: null, quantity: null, message: "more shares than the feed holds" }],
    });
    mockApi({ "POST /accounts/{account_id}/lot-imports": ok(capture({ conflicts: 1, symbols: [refused] })) });
    const { user } = open();
    await pick(user, KNOWN);
    await screen.findByRole("table", { name: "Preview" });
    expect(screen.queryByRole("button", { name: /^Import/ })).not.toBeInTheDocument();
  });

  it("says a file imported before changes nothing", async () => {
    mockApi({ "POST /accounts/{account_id}/lot-imports": ok(capture({ retry: true, capture_id: "c-0", as_of: "2026-10-01" })) });
    const { user } = open();
    await pick(user, KNOWN);
    expect(await screen.findByText("Imported before, as of Oct 1, 2026. Nothing to change.")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^Import/ })).not.toBeInTheDocument();
  });

  it("reads the date order from the file unless the person picks one, and asks when the file does not settle it", async () => {
    mockApi({
      "POST /accounts/{account_id}/lot-imports": (init) => (init.body as { date_format?: string }).date_format
        ? ok(capture())
        : fail(422, {
          code: "date_order_unknown", row: null, column: null, missing: [], columns: [], detected: {},
          message: "the file's dates do not say whether the day or the month comes first: pick the date order (date_format mdy or dmy)",
        }),
    });
    const { user } = open("a-3");
    const dates = screen.getByRole("group", { name: "Dates" });
    expect(within(dates).getByRole("button", { name: "Detect" })).toHaveAttribute("aria-pressed", "true");
    await pick(user, KNOWN);
    expect(await screen.findByRole("alert")).toHaveTextContent(/^Pick the date order: MM\/DD or DD\/MM\.$/);
    expect(within(dates).getByRole("button", { name: "MM/DD/YYYY" })).toHaveFocus();
    expect(bodies()[0]).not.toHaveProperty("date_format");
    await user.click(within(dates).getByRole("button", { name: "DD/MM/YYYY" }));
    await screen.findByRole("table", { name: "Preview" });
    expect(bodies().at(-1)).toMatchObject({ date_format: "dmy" });
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    await user.click(screen.getByLabelText("Some lots only"));
    await waitFor(() => expect(bodies().at(-1)).toMatchObject({ completeness: "partial", date_format: "dmy" }));
    const asOf = screen.getByLabelText("As of");
    await user.clear(asOf);
    await user.type(asOf, "2026-10-31");
    await waitFor(() => expect(bodies().at(-1)).toMatchObject({ as_of: "2026-10-31", date_format: "dmy", completeness: "partial" }));
    // Only a column mapping is remembered; the date order starts on Detect.
    expect(window.localStorage.getItem(`${LOT_IMPORT_KEY}.a-3`)).toBeNull();
  });

  it("refuses a file over the size cap before reading it", async () => {
    const { user } = open();
    await pick(user, "x".repeat(5_000_001));
    expect(await screen.findByRole("alert")).toHaveTextContent("This file is too large to import at once. Split it by symbol.");
    expect(imports()).toEqual([]);
  });

  it("shows only the answer to the latest request", async () => {
    let release: (reply: ReturnType<typeof ok>) => void = () => {};
    mockApi({
      "POST /accounts/{account_id}/lot-imports": (init) => (init.body as { content: string }).content === KNOWN
        ? new Promise((resolve) => { release = resolve; })
        : ok(capture({ symbols: [plan("FUNDX")] })),
    });
    const { user } = open();
    await pick(user, KNOWN);
    await pick(user, ONE_HOLDING, "other.csv");
    const table = await screen.findByRole("table", { name: "Preview" });
    release(ok(capture()));
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(within(table).queryByText("SYNTH")).toBeNull();
    expect(within(screen.getByRole("table", { name: "Preview" })).getByText("FUNDX")).toBeVisible();
  });

  it("previews again when the lots changed since the preview", async () => {
    let previews = 0;
    mockApi({
      "POST /accounts/{account_id}/lot-imports": (init) => {
        if ((init.body as { dry_run: boolean }).dry_run) {
          previews += 1;
          return ok(capture({ plan_hash: `h${previews}` }));
        }
        return fail(409, { code: "preview_stale", message: "the lots changed since the preview", plan_hash: "h2" });
      },
    });
    const { user } = open();
    await pick(user, KNOWN);
    await screen.findByRole("table", { name: "Preview" });
    await user.click(screen.getByRole("button", { name: "Import" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Changed since the preview. Check it again.");
    await waitFor(() => expect(previews).toBe(2));
    await waitFor(() => expect(screen.getByRole("button", { name: "Import" })).toBeEnabled());
    await user.click(screen.getByRole("button", { name: "Import" }));
    await waitFor(() => expect(bodies().filter((b) => b.dry_run === false).map((b) => b.expect_hash)).toEqual(["h1", "h2"]));
  });
});
