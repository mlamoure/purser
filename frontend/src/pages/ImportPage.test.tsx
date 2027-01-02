import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { Route, Routes } from "react-router-dom";
import { describe, expect, it } from "vitest";
import { meQuery } from "../lib/me";
import { apiMock, fail, mockApi, ok, type CallInit } from "../test/api";
import { accountOut, counts, importResult, previewAccount, previewResponse } from "../test/fixtures";
import { renderWithProviders } from "../test/render";
import type { Preview } from "./import/model";
import ImportPage from "./ImportPage";

// The API's own answers for synthetic files of each type, recorded from the
// backend (tests/import_page_fixtures.py; tests/test_import_page_fixtures.py
// fails when one no longer matches): never a hand-written shape for the flows
// per file type (#1127 review).
const raw = import.meta.glob("../test/import-fixtures/*.json", {
  query: "?raw",
  import: "default",
  eager: true,
}) as Record<string, string>;
type Answers = Record<string, unknown> & { file?: string };
const fixture = (name: string): Answers => JSON.parse(raw[`../test/import-fixtures/${name}.json`]) as Answers;
const QIF_ANSWERS = fixture("qif");
const CSV_ANSWERS = fixture("csv");
const QUICKEN_ANSWERS = fixture("quicken");

const SQLITE = "SQLite format 3\u0000synthetic";
const CHECKING = accountOut({
  id: "00000000-0000-0000-0000-000000000001",
  name: "Everyday Checking",
  path: "assets.everyday_checking",
});
const BROKERAGE = accountOut({
  id: "00000000-0000-0000-0000-0000000000b1",
  name: "Example Brokerage",
  path: "assets.example_brokerage",
  type: "brokerage",
});

function renderPage({ admin = true }: { admin?: boolean } = {}) {
  const view = renderWithProviders(
    <Routes>
      <Route path="/import" element={<ImportPage />} />
      <Route path="/" element={<p>overview</p>} />
    </Routes>,
    { route: "/import" },
  );
  view.queryClient.setQueryData(meQuery.queryKey, {
    scopes: admin ? ["read", "write", "admin"] : ["read", "write"],
  } as never);
  return view;
}

async function upload(user: ReturnType<typeof renderPage>["user"], body: string, name: string) {
  await user.upload(screen.getByLabelText("File to import"), new File([body], name));
}

const bodyOf = (init: CallInit) => init.body as Record<string, unknown>;
/** The request part of a Quicken upload, parsed. */
const requestOf = (init: CallInit) => JSON.parse((init.body as { request: string }).request);
const rail = () => screen.getByRole("list", { name: "Import steps" });
const suggestedMap = (answers: Answers, key: string) =>
  (answers[key] as { suggested_request: { account_map: unknown } }).suggested_request.account_map;

describe("Import page, on the API's own answers", () => {
  it("a QIF file with nothing to decide: straight to Review, one click, Review's count is the commit's", async () => {
    mockApi({
      "GET /accounts": ok([CHECKING]),
      "GET /categories": ok([]),
      "POST /import/qif/preview": (init) =>
        ok(bodyOf(init).account_map ? QIF_ANSWERS.preview_suggested : QIF_ANSWERS.preview_first),
      "POST /import/qif": ok(QIF_ANSWERS.result),
    });
    const { user } = renderPage();
    await upload(user, QIF_ANSWERS.file!, "checking-2026.qif");

    const heading = await screen.findByRole("heading", { name: /5 new transactions from .* into 2 accounts\./ });
    await waitFor(() => expect(heading).toHaveFocus());
    expect(within(rail()).getByText("Review").closest("[aria-current]")).toHaveAttribute("aria-current", "step");
    expect(screen.getByText("New accounts: Rainy Day Savings.")).toBeInTheDocument();
    expect(screen.getByText("Into accounts you have: Everyday Checking.")).toBeInTheDocument();
    expect(screen.getByText("New tags: Beach trip on 2 transactions, Birthday on 1.")).toBeInTheDocument();
    // The old uncleared rows: the API's own date, pre-ticked.
    expect(screen.getByLabelText("Post uncleared rows dated before")).toHaveValue("2026-08-19");

    await user.click(screen.getByRole("button", { name: "Import 5 transactions" }));
    expect(await screen.findByRole("heading", { name: "Imported 5 new transactions" })).toBeInTheDocument();
    expect(screen.getByText(/^1 account, 6 categories and 2 tags were created\./)).toBeInTheDocument();
    const sent = bodyOf(apiMock.POST.mock.calls.at(-1)![1] as CallInit);
    expect(sent.account_map).toEqual(suggestedMap(QIF_ANSWERS, "preview_first"));
  });

  it("a bank CSV that names no account: the person names the new account; nothing is pre-chosen or created early", async () => {
    mockApi({
      "GET /accounts": ok([CHECKING]),
      "GET /categories": ok([]),
      "POST /import/csv/preview": (init) => {
        const map = bodyOf(init).account_map as Record<string, unknown> | undefined;
        return ok(map && Object.keys(map).length ? CSV_ANSWERS.preview_created : CSV_ANSWERS.preview_first);
      },
      "POST /import/csv": ok(CSV_ANSWERS.result),
    });
    const { user } = renderPage();
    await upload(user, CSV_ANSWERS.file!, "activity.csv");

    const row = (await screen.findByText("The file's rows")).closest("tr")!;
    const select = within(row).getByRole("combobox", { name: "Into Purser account for the file" });
    expect(select).toHaveValue("");
    expect(within(select).queryByText(/Imported account/)).not.toBeInTheDocument();
    // No categories in this file: the step is not on the way.
    expect(within(rail()).queryByText("Categories")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Next: review" })).toBeDisabled();

    await user.selectOptions(select, "__named__");
    await user.type(
      within(row).getByRole("textbox", { name: "Name of the new account for the file's rows" }),
      "Example Bank",
    );
    await waitFor(() => expect(screen.getByRole("button", { name: "Next: review" })).toBeEnabled());
    await user.click(screen.getByRole("button", { name: "Next: review" }));
    expect(await screen.findByText("New accounts: Example Bank.")).toBeInTheDocument();
    await user.click(await screen.findByRole("button", { name: "Import 3 transactions" }));
    expect(await screen.findByRole("heading", { name: "Imported 3 new transactions" })).toBeInTheDocument();
    expect(apiMock.POST).toHaveBeenLastCalledWith("/import/csv", {
      body: expect.objectContaining({
        account_map: { __default__: { create: { name: "Example Bank", type: "checking" } } },
      }),
    });
    expect(apiMock.POST).not.toHaveBeenCalledWith("/accounts", expect.anything());
  });

  it("a Quicken file with a fund that has no ticker: the API's needs_symbol asks for one before Review", async () => {
    mockApi({
      "GET /accounts": ok([CHECKING]),
      "GET /categories": ok([]),
      "POST /import/quicken/preview": (init) => {
        const req = requestOf(init);
        if (req.investments?.security_map?.["EXAMPLE PLAN FUND"]) return ok(QUICKEN_ANSWERS.preview_symbol);
        return ok(req.account_map ? QUICKEN_ANSWERS.preview_suggested : QUICKEN_ANSWERS.preview_first);
      },
      "POST /import/quicken": ok(QUICKEN_ANSWERS.result),
    });
    const { user } = renderPage();
    await upload(user, SQLITE, "data");

    // Two previews: as sent, then the suggested request's own.
    await screen.findByRole("heading", { name: "Investment accounts" });
    expect(apiMock.POST).toHaveBeenCalledTimes(2);
    expect(requestOf(apiMock.POST.mock.calls[0][1] as CallInit)).toEqual({ investments: {} });
    const box = screen.getByRole("textbox", { name: "Symbol for EXAMPLE PLAN FUND" });
    expect(screen.getByRole("button", { name: "Next: review" })).toBeDisabled();
    await user.type(box, "EXPLAN");
    await user.click(screen.getByRole("checkbox", { name: "I'll enter its prices" }));
    await user.click(screen.getByRole("button", { name: "Next: review" }));

    expect(await screen.findByRole("heading", { name: "Here is what the import will do" })).toBeInTheDocument();
    const sent = requestOf(apiMock.POST.mock.calls.at(-1)![1] as CallInit);
    expect(sent.investments.security_map).toEqual({ "EXAMPLE PLAN FUND": "EXPLAN" });
    expect(sent.investments.skip_providers).toEqual(["EXPLAN"]);
    // Every account the import creates, investment accounts included.
    expect(screen.getByText(/New accounts: .*Brokerage One.*Old Plan|New accounts: .*Old Plan.*Brokerage One/)).toBeInTheDocument();
    // Every transaction that lands, the investment cash rows included.
    await user.click(screen.getByRole("button", { name: "Import 16 transactions" }));
    expect(await screen.findByText("Checked against Quicken")).toBeInTheDocument();
    expect(apiMock.POST.mock.calls.at(-1)![0]).toBe("/import/quicken");
  });

  it("a member's Quicken file: the Investments step with the note, investment accounts left out, an import that goes through", async () => {
    mockApi({
      "GET /accounts": ok([CHECKING]),
      "GET /categories": ok([]),
      "POST /import/quicken/preview": (init) =>
        ok(
          requestOf(init).account_map
            ? QUICKEN_ANSWERS.member_preview_suggested
            : QUICKEN_ANSWERS.member_preview_first,
        ),
    });
    mockApi({ "GET /accounts": ok([CHECKING, BROKERAGE]) });
    const { user } = renderPage({ admin: false });
    await upload(user, SQLITE, "data");

    const heading = await screen.findByRole("heading", { name: "Investment accounts" });
    await waitFor(() => expect(heading).toHaveFocus());
    expect(
      screen.getByText(/Only an admin can create accounts whose holdings are entered by hand\. You can send one into an existing brokerage account/),
    ).toBeInTheDocument();
    for (const name of ["Brokerage One", "Old Plan"])
      expect(screen.getByRole("combobox", { name: `Into Purser account for ${name}` })).toHaveValue("__skip__");
    await user.click(screen.getByRole("button", { name: "Next: review" }));
    expect(await screen.findByRole("heading", { name: "Here is what the import will do" })).toBeInTheDocument();
    // Nothing changed since the count: no new upload, nothing held.
    expect(apiMock.POST).toHaveBeenCalledTimes(2);
    expect(screen.getByRole("button", { name: "Import 5 transactions" })).toBeEnabled();

    expect(screen.getByText(/Investment accounts left out: Brokerage One, Old Plan\. Only an admin/)).toBeInTheDocument();

    // Creating a holdings account holds the member; an existing brokerage
    // account is the member's to choose, as the server allows.
    await user.click(screen.getByRole("button", { name: "Back" }));
    const plan = screen.getByRole("combobox", { name: "Into Purser account for Old Plan" });
    await user.selectOptions(plan, "__create__");
    expect(screen.getByRole("button", { name: "Next: review" })).toBeDisabled();
    await user.selectOptions(plan, "assets.example_brokerage");
    expect(screen.getByRole("button", { name: "Next: review" })).toBeEnabled();
    // The request keeps the API's investment part, so the account is imported.
    await user.click(screen.getByRole("button", { name: "Next: review" }));
    await screen.findByRole("heading", { name: "Here is what the import will do" });
    const sent = requestOf(apiMock.POST.mock.calls.at(-1)![1] as CallInit);
    expect(sent.account_map["Old Plan"]).toBe("assets.example_brokerage");
    const suggested = QUICKEN_ANSWERS.member_preview_suggested as { suggested_request: { investments: unknown } };
    expect(sent.investments).toEqual(suggested.suggested_request.investments);
  });

  it("a refused name holds Next with the server's sentence, and Review never shows another request", async () => {
    mockApi({
      "GET /accounts": ok([CHECKING]),
      "GET /categories": ok([]),
      "POST /import/csv/preview": (init) => {
        const map = bodyOf(init).account_map as Record<string, { create?: { name?: string } }> | undefined;
        const name = map?.__default__?.create?.name;
        if (name === "Everyday Checking")
          return fail(422, "cannot create '__default__' at assets.everyday_checking: an account is already there");
        return ok(name ? CSV_ANSWERS.preview_created : CSV_ANSWERS.preview_first);
      },
    });
    const { user } = renderPage();
    await upload(user, CSV_ANSWERS.file!, "activity.csv");
    const row = (await screen.findByText("The file's rows")).closest("tr")!;
    await user.selectOptions(within(row).getByRole("combobox", { name: "Into Purser account for the file" }), "__named__");
    await user.type(within(row).getByRole("textbox", { name: /Name of the new account/ }), "Everyday Checking");

    const refusal = await screen.findByText(/cannot create the file's account at assets\.everyday_checking/);
    expect(refusal).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Next: review" })).toBeDisabled();
    // Another name: the refusal goes, Next is free.
    await user.type(within(row).getByRole("textbox", { name: /Name of the new account/ }), " Two");
    await waitFor(() => expect(screen.getByRole("button", { name: "Next: review" })).toBeEnabled());
    expect(screen.queryByText(/an account is already there/)).not.toBeInTheDocument();
  });

  it("a refused Categories choice holds Categories only: Back to Accounts is free", async () => {
    mockApi({
      "GET /accounts": ok([CHECKING]),
      "GET /categories": ok([]),
      "POST /import/qif/preview": (init) => {
        const body = bodyOf(init);
        if ((body.category_map as Record<string, unknown> | undefined)?.Dining === null)
          return fail(422, "category_map['Dining']: refused for this test");
        return ok(body.account_map ? QIF_ANSWERS.preview_suggested : QIF_ANSWERS.preview_first);
      },
    });
    const { user } = renderPage();
    await upload(user, QIF_ANSWERS.file!, "checking-2026.qif");
    await screen.findByRole("heading", { name: /new transactions from/ });
    await user.click(screen.getByRole("button", { name: "Back" }));
    await user.selectOptions(screen.getByRole("combobox", { name: "Where Dining goes" }), "__none__");
    expect(await screen.findByText(/refused for this test/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Next: review" })).toBeDisabled();

    await user.click(screen.getByRole("button", { name: "Back" }));
    expect(await screen.findByRole("heading", { name: /Accounts/ })).toBeInTheDocument();
    expect(screen.queryByText(/refused for this test/)).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Next: categories" }));
    expect(await screen.findByText(/refused for this test/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Next: review" })).toBeDisabled();
  });

  it("uses only the newest preview, and holds Import while one is on its way", async () => {
    let release: () => void = () => undefined;
    let calls = 0;
    mockApi({
      "GET /accounts": ok([CHECKING]),
      "GET /categories": ok([]),
      "POST /import/qif/preview": async (init) => {
        calls += 1;
        if (!bodyOf(init).account_map) return ok(QIF_ANSWERS.preview_first);
        const answer = { ...(QIF_ANSWERS.preview_suggested as object), new_transactions: calls };
        // The first change answers late: after the second.
        if (calls === 3) await new Promise<void>((resolve) => (release = resolve));
        return ok(answer);
      },
    });
    const { user } = renderPage();
    await upload(user, QIF_ANSWERS.file!, "checking-2026.qif");
    await screen.findByRole("button", { name: "Import 2 transactions" });

    const box = screen.getByRole("checkbox", { name: /dated before/ });
    await user.click(box); // preview 3: held back
    expect(screen.getByRole("button", { name: /^Import/ })).toBeDisabled();
    await user.click(box); // preview 4: answers at once
    await waitFor(() => expect(screen.getByRole("button", { name: "Import 4 transactions" })).toBeEnabled());
    release();
    // The late answer to the older request changes nothing.
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(screen.getByRole("button", { name: "Import 4 transactions" })).toBeEnabled();
  });
});

describe("Import page, a target picked by hand (#1700)", () => {
  const SECOND = accountOut({
    id: "00000000-0000-0000-0000-0000000000c1",
    name: "Second Checking",
    path: "assets.second_checking",
    feed_provider: "simplefin",
  });
  const CARD = accountOut({
    id: "00000000-0000-0000-0000-0000000000c2",
    name: "Example Card",
    path: "liabilities.example_card",
    type: "credit_card",
  });
  type Sent = { account_map?: Record<string, unknown>; account_options?: Record<string, unknown> };
  /** The API's answer for the request: as picked, then with its options. */
  function answerFor(init: CallInit) {
    const { account_map = {}, account_options = {} } = bodyOf(init) as Sent;
    const target = account_map.__default__;
    const pick =
      target === SECOND.path ? "feed" : target === CARD.path ? "card" : typeof target === "object" ? "new_card" : null;
    if (!pick) return ok(target ? CSV_ANSWERS.preview_created : CSV_ANSWERS.preview_first);
    return ok(CSV_ANSWERS["__default__" in account_options ? `preview_${pick}` : `preview_${pick}_picked`]);
  }
  const lastOptions = () => (bodyOf(apiMock.POST.mock.calls.at(-1)![1] as CallInit) as Sent).account_options;
  const settled = () => waitFor(() => expect(screen.getByRole("button", { name: "Next: review" })).toBeEnabled());

  async function open() {
    mockApi({
      "GET /accounts": ok([CHECKING, SECOND, CARD]),
      "GET /categories": ok([]),
      "POST /import/csv/preview": answerFor,
      "POST /import/csv": ok(CSV_ANSWERS.result),
    });
    const { user } = renderPage();
    await upload(user, CSV_ANSWERS.file!, "activity.csv");
    const select = await screen.findByRole("combobox", { name: "Into Purser account for the file" });
    return { user, select };
  }

  it("an account with a bank feed: the suggested cutoff is filled in, counted and committed", async () => {
    const { user, select } = await open();
    await user.selectOptions(select, SECOND.path);

    expect(await screen.findByLabelText("Feed cutoff for the file")).toHaveValue("2026-03-03");
    expect(screen.queryByRole("checkbox", { name: /flip their signs/ })).not.toBeInTheDocument();
    await settled();
    expect(lastOptions()).toEqual({ __default__: { cutoff: "2026-03-03" } });
    await user.click(screen.getByRole("button", { name: "Next: review" }));
    await user.click(await screen.findByRole("button", { name: "Import 1 transaction" }));
    await screen.findByRole("heading", { name: /^Imported/ });
    expect(apiMock.POST.mock.calls.at(-1)![0]).toBe("/import/csv");
    expect(lastOptions()).toEqual({ __default__: { cutoff: "2026-03-03" } });
  });

  it("another target: the first one's cutoff goes, and the new one's suggestion comes", async () => {
    const { user, select } = await open();
    await user.selectOptions(select, SECOND.path);
    await screen.findByLabelText("Feed cutoff for the file");
    await settled();

    await user.selectOptions(select, CARD.path);
    const flip = await screen.findByRole("checkbox", {
      name: "Amounts look reversed for a credit card: flip their signs",
    });
    expect(flip).toBeChecked();
    expect(screen.queryByLabelText("Feed cutoff for the file")).not.toBeInTheDocument();
    await settled();
    expect(lastOptions()).toEqual({ __default__: { invert: true } });

    // An account with no feed and ordinary signs: nothing is carried over.
    await user.selectOptions(select, CHECKING.path);
    await settled();
    expect(lastOptions()).toEqual({});
    expect(screen.queryByRole("checkbox", { name: /flip their signs/ })).not.toBeInTheDocument();
  });

  it("the person's own cutoff stays, cleared or changed, until they change the target", async () => {
    const { user, select } = await open();
    await user.selectOptions(select, SECOND.path);
    const cutoff = await screen.findByLabelText("Feed cutoff for the file");
    await settled();

    fireEvent.change(cutoff, { target: { value: "2026-03-05" } });
    await settled();
    expect(lastOptions()).toEqual({ __default__: { cutoff: "2026-03-05" } });
    // Another date order reads the file again and keeps it.
    await user.selectOptions(screen.getByRole("combobox", { name: "Date order" }), "dmy");
    await user.click(await screen.findByRole("button", { name: "Back" }));
    expect(lastOptions()).toEqual({ __default__: { cutoff: "2026-03-05" } });
    expect(await screen.findByLabelText("Feed cutoff for the file")).toHaveValue("2026-03-05");

    fireEvent.change(screen.getByLabelText("Feed cutoff for the file"), { target: { value: "" } });
    await settled();
    expect(lastOptions()).toEqual({ __default__: { cutoff: null } });
    expect(screen.getByLabelText("Feed cutoff for the file")).toHaveValue("");

    const again = screen.getByRole("combobox", { name: "Into Purser account for the file" });
    await user.selectOptions(again, CARD.path);
    await screen.findByRole("checkbox", { name: /flip their signs/ });
    await user.selectOptions(again, SECOND.path);
    expect(await screen.findByLabelText("Feed cutoff for the file")).toHaveValue("2026-03-03");
  });

  it.each([
    ["cutoff", "feed", SECOND.path, { cutoff: "2026-03-03" }],
    ["flip", "card", CARD.path, { invert: true }],
  ])("another date order does not bring back the %s of the account the file matched first", async (_, pick, path, option) => {
    // The recorded answers, for a file that names its account and finds it.
    const named = (answer: string) =>
      ok(JSON.parse(JSON.stringify(CSV_ANSWERS[answer]).replaceAll("__default__", "Checking")));
    mockApi({
      "GET /accounts": ok([CHECKING, SECOND, CARD]),
      "GET /categories": ok([]),
      "POST /import/csv/preview": (init) => {
        const { account_map = {} } = bodyOf(init) as Sent;
        if (account_map.Checking === CHECKING.path) return named("preview_created");
        return named(account_map.Checking ? `preview_${pick}` : `preview_${pick}_picked`);
      },
      "POST /import/csv": ok(CSV_ANSWERS.result),
    });
    const { user } = renderPage();
    await upload(user, CSV_ANSWERS.file!, "activity.csv");
    await screen.findByRole("button", { name: /^Import \d/ });
    const sent = () => bodyOf(apiMock.POST.mock.calls.at(-1)![1] as CallInit) as Sent;
    expect(sent()).toMatchObject({ account_map: { Checking: path }, account_options: { Checking: option } });
    expect(screen.queryByText("Purser will flip the signs of amounts in Checking.") !== null).toBe(pick === "card");

    await user.click(screen.getByRole("button", { name: "Back" }));
    await user.selectOptions(screen.getByRole("combobox", { name: "Into Purser account for Checking" }), CHECKING.path);
    await settled();
    await user.selectOptions(screen.getByRole("combobox", { name: "Date order" }), "dmy");
    await user.click(await screen.findByRole("button", { name: /^Import \d/ }));
    await screen.findByRole("heading", { name: /^Imported/ });
    expect(apiMock.POST.mock.calls.at(-1)![0]).toBe("/import/csv");
    expect(sent().account_map).toEqual({ Checking: CHECKING.path });
    expect(sent().account_options).toEqual({});
  });

  it.each([null, "2026-05-01"])("counts and commits a Quicken remap with the new cutoff %s", async (cutoff) => {
    const uncleared = { action: "post", days: 90 };
    const first = structuredClone(QUICKEN_ANSWERS.preview_first) as Preview;
    const counted = structuredClone(QUICKEN_ANSWERS.preview_suggested) as Preview;
    const name = CHECKING.name;
    for (const preview of [first, counted]) {
      preview.accounts = preview.accounts.filter((a) => a.name === name);
      preview.investments = null;
      preview.category_details = [];
      preview.suggested_request = {
        account_map: { [name]: CHECKING.path }, category_map: {},
        account_options: { [name]: { cutoff: "2026-03-03", uncleared } },
      };
    }
    mockApi({
      "GET /accounts": ok([CHECKING, SECOND]),
      "GET /categories": ok([]),
      "POST /import/quicken/preview": (init) => {
        const req = requestOf(init);
        if (!req.account_map) return ok(first);
        const row = counted.accounts[0];
        if (req.account_map[name] !== SECOND.path) return ok(counted);
        return ok({ ...counted, accounts: [{ ...row, mapped: SECOND, default_cutoff: cutoff }] });
      },
      "POST /import/quicken": ok(QUICKEN_ANSWERS.result),
    });
    const { user } = renderPage();
    await upload(user, SQLITE, "data");
    await user.click(await screen.findByRole("button", { name: "Back" }));
    await user.selectOptions(screen.getByRole("combobox", { name: "Into Purser account for Everyday Checking" }), SECOND.path);
    await user.click(screen.getByRole("button", { name: "Next: review" }));
    const commit = await screen.findByRole("button", { name: /^Import \d/ });
    const last = () => requestOf(apiMock.POST.mock.calls.at(-1)![1] as CallInit);
    const expected = cutoff ? { cutoff, uncleared } : { uncleared };
    expect(last().account_options[name]).toEqual(expected);
    await user.click(commit);
    expect(apiMock.POST.mock.calls.at(-1)![0]).toBe("/import/quicken");
    expect(last().account_options[name]).toEqual(expected);
  });

  it("a flip the person turns off stays off, on a card the import creates too", async () => {
    const { user, select } = await open();
    await user.selectOptions(select, "__named__");
    await user.selectOptions(screen.getByRole("combobox", { name: /^Type of the new account/ }), "credit_card");
    await user.type(screen.getByRole("textbox", { name: /^Name of the new account/ }), "N");
    const flip = await screen.findByRole("checkbox", {
      name: "Amounts look reversed for a credit card: flip their signs",
    });
    expect(flip).toBeChecked();
    await settled();
    await user.click(flip);
    await settled();
    expect(lastOptions()).toEqual({ __default__: { invert: false } });
    expect(screen.getByRole("checkbox", { name: /flip their signs/ })).not.toBeChecked();
  });
});

describe("Import page, single states", () => {
  it("asks for a fresh count when a Quicken request changes on Review", async () => {
    // The recorded answer, with one uncleared row on the checking account so
    // Review offers the old-uncleared box to change.
    const withUncleared = JSON.parse(JSON.stringify(QUICKEN_ANSWERS.preview_symbol)) as {
      accounts: { name: string; counts: { uncleared: number } }[];
    };
    withUncleared.accounts.find((a) => a.name === "Everyday Checking")!.counts.uncleared = 1;
    mockApi({
      "GET /accounts": ok([CHECKING]),
      "GET /categories": ok([]),
      "POST /import/quicken/preview": (init) => {
        const req = requestOf(init);
        if (req.investments?.security_map?.["EXAMPLE PLAN FUND"]) return ok(withUncleared);
        return ok(req.account_map ? QUICKEN_ANSWERS.preview_suggested : QUICKEN_ANSWERS.preview_first);
      },
    });
    const { user } = renderPage();
    await upload(user, SQLITE, "data");
    await screen.findByRole("heading", { name: "Investment accounts" });
    await user.type(screen.getByRole("textbox", { name: "Symbol for EXAMPLE PLAN FUND" }), "EXPLAN");
    await user.click(screen.getByRole("button", { name: "Next: review" }));
    await screen.findByRole("heading", { name: "Here is what the import will do" });
    await user.click(screen.getByRole("checkbox", { name: /Post .* dated before/ }));
    expect(screen.getByRole("button", { name: "Count again" })).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Count again" }));
    expect(requestOf(apiMock.POST.mock.calls.at(-1)![1] as CallInit).uncleared_older_than).toBeNull();
  });

  it("offers the API's cutoff for months the ledger already holds, and sends it", async () => {
    const overlapping = JSON.parse(JSON.stringify(QUICKEN_ANSWERS.preview_symbol)) as Record<string, unknown>;
    overlapping.overlaps = [
      {
        file_accounts: ["Everyday Checking"],
        account: { id: "00000000-0000-0000-0000-000000000001", path: "assets.everyday_checking" },
        rows: 2,
        held_rows: 3,
        months: [{ month: "2026-02", rows: 2, held_rows: 3, difference: "20.0000" }],
        cutoff: "2026-02-15",
      },
    ];
    mockApi({
      "GET /accounts": ok([CHECKING]),
      "GET /categories": ok([]),
      "POST /import/quicken/preview": (init) => {
        const req = requestOf(init);
        if (req.investments?.security_map?.["EXAMPLE PLAN FUND"]) return ok(overlapping);
        return ok(req.account_map ? QUICKEN_ANSWERS.preview_suggested : QUICKEN_ANSWERS.preview_first);
      },
    });
    const { user } = renderPage();
    await upload(user, SQLITE, "data");
    await screen.findByRole("heading", { name: "Investment accounts" });
    await user.type(screen.getByRole("textbox", { name: "Symbol for EXAMPLE PLAN FUND" }), "EXPLAN");
    await user.click(screen.getByRole("button", { name: "Next: review" }));
    await screen.findByRole("heading", { name: "Here is what the import will do" });
    expect(screen.queryByText(/through the API/)).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: /Import only what is older than/ }));
    await user.click(screen.getByRole("button", { name: "Count again" }));
    const sent = requestOf(apiMock.POST.mock.calls.at(-1)![1] as CallInit);
    expect(sent.account_options["Everyday Checking"].cutoff).toBe("2026-02-15");
  });

  it("clears a Quicken refusal as soon as the choice it names changes", async () => {
    mockApi({
      "GET /accounts": ok([CHECKING]),
      "GET /categories": ok([]),
      "POST /import/quicken/preview": (init) => {
        const req = requestOf(init);
        if (req.investments?.security_map?.["EXAMPLE PLAN FUND"])
          return fail(422, "cannot create 'Everyday Checking' at assets.everyday_checking: refused for this test");
        return ok(req.account_map ? QUICKEN_ANSWERS.preview_suggested : QUICKEN_ANSWERS.preview_first);
      },
    });
    const { user } = renderPage();
    await upload(user, SQLITE, "data");
    await screen.findByRole("heading", { name: "Investment accounts" });
    await user.type(screen.getByRole("textbox", { name: "Symbol for EXAMPLE PLAN FUND" }), "EXPLAN");
    await user.click(screen.getByRole("button", { name: "Next: review" }));
    // Shown on Accounts, the step whose account the sentence names.
    expect(await screen.findByText(/refused for this test/)).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: /Accounts/ })).toBeInTheDocument();
    await user.selectOptions(screen.getByRole("combobox", { name: /Into Purser account for Everyday Checking/ }), "__skip__");
    expect(screen.queryByText(/refused for this test/)).not.toBeInTheDocument();
  });

  it("holds Next on a closed match with rows to write, and offers neither the closed account nor a create at its path", async () => {
    const closed = accountOut({
      id: "a-9",
      name: "Example Card",
      path: "liabilities.example_card",
      closed_at: "2025-01-01T00:00:00Z",
    });
    mockApi({
      "GET /accounts": ok([CHECKING, closed]),
      "GET /categories": ok([]),
      "POST /import/qif/preview": ok({
        ...previewResponse([
          previewAccount({
            name: "Example Card",
            transactions: 2,
            counts: counts({ in_file: 2, would_import: 2 }),
            suggested_path: "liabilities.example_card",
            existing_account: {
              id: "a-9",
              path: "liabilities.example_card",
              match: "path",
              closed: true,
              review: "liabilities.example_card is closed and takes no new rows",
            },
          }),
        ]),
        new_transactions: 2,
        suggested_request: { account_map: {}, category_map: {}, account_options: {} },
      }),
    });
    const { user } = renderPage();
    await upload(user, "!Type:CCard\n", "card.qif");

    const row = (await screen.findByText("Example Card", { selector: "div" })).closest("tr")!;
    expect(within(row).getByText(/is closed and takes no new rows\. Reopen it/)).toBeInTheDocument();
    const select = within(row).getByRole("combobox");
    expect(within(select).queryByRole("option", { name: /^Create new: Example Card/ })).not.toBeInTheDocument();
    expect(within(select).queryByRole("option", { name: /Example Card \(closed\)/ })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Next/ })).toBeDisabled();
    await user.selectOptions(select, "__named__");
    await user.type(within(row).getByRole("textbox", { name: /Name of the new account/ }), "Example Card 2");
    await waitFor(() => expect(screen.getByRole("button", { name: /Next/ })).toBeEnabled());
  });

  it("a Quicken account of a type Purser does not know keeps the name the person typed when they come back to Accounts", async () => {
    // The recorded answers, with Everyday Checking of an unknown type and the
    // request holding the name the person typed for it.
    const unknown = (answer: unknown) => {
      const copy = JSON.parse(JSON.stringify(answer)) as {
        accounts: { name: string; suggested_type: string | null; existing_account: unknown }[];
        suggested_request: { account_map: Record<string, unknown> };
      };
      const row = copy.accounts.find((a) => a.name === "Everyday Checking")!;
      row.suggested_type = null;
      row.existing_account = null;
      copy.suggested_request.account_map["Everyday Checking"] = {
        create: { name: "Example Travel Fund", type: "savings" },
      };
      return copy;
    };
    mockApi({
      "GET /accounts": ok([]),
      "GET /categories": ok([]),
      "POST /import/quicken/preview": (init) =>
        ok(unknown(requestOf(init).account_map ? QUICKEN_ANSWERS.preview_suggested : QUICKEN_ANSWERS.preview_first)),
    });
    const { user } = renderPage();
    await upload(user, SQLITE, "data");
    await screen.findByRole("heading", { name: "Investment accounts" });
    while (!screen.queryByRole("combobox", { name: "Into Purser account for Everyday Checking" }))
      await user.click(screen.getByRole("button", { name: "Back" }));
    expect(screen.getByRole("combobox", { name: "Into Purser account for Everyday Checking" })).toHaveValue("__named__");
    expect(screen.getByRole("textbox", { name: "Name of the new account for Everyday Checking" })).toHaveValue(
      "Example Travel Fund",
    );
  });

  it("lists an account the file names only in transfers, left out by the starting request", async () => {
    mockApi({
      "GET /accounts": ok([CHECKING]),
      "GET /categories": ok([]),
      "POST /import/qif/preview": ok({
        ...previewResponse([
          previewAccount({
            name: "Everyday Checking",
            mapped: { id: "a-1", path: "assets.everyday_checking", type: "checking" },
            transactions: 2,
            counts: counts({ in_file: 2, would_import: 1, one_leg_transfers: 1 }),
          }),
          previewAccount({ name: "Example Elsewhere", transactions: 0, counts: counts(), transfers_only: true }),
        ]),
        new_transactions: 2,
        suggested_request: {
          account_map: { "Everyday Checking": "assets.everyday_checking", "Example Elsewhere": null },
          category_map: {},
          account_options: {},
        },
      }),
    });
    const { user } = renderPage();
    await upload(user, "!Type:Bank\n", "checking-2026.qif");
    expect(await screen.findByText(/go to accounts you left out and import one-sided/)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Back" }));
    const row = (await screen.findByText("Example Elsewhere")).closest("tr")!;
    expect(within(row).getByText("Named only in transfers")).toBeInTheDocument();
    expect(within(row).getByText("Its transfers import as one-sided rows")).toBeInTheDocument();
  });

  it("says plainly why a file cannot be read, with advice that fits the file type", async () => {
    mockApi({
      "GET /accounts": ok([]),
      "GET /categories": ok([]),
      "POST /import/quicken/preview": fail(422, { code: "in_use", message: "the uploaded file is open" }),
    });
    const { user } = renderPage();
    await upload(user, SQLITE, "data");
    expect(await screen.findByRole("alert")).toHaveTextContent("Quicken still has this file open");

    mockApi({
      "POST /import/qif/preview": {
        error: { detail: "request body too large: the limit is 33554432 bytes" },
        status: 413,
      },
    });
    await user.click(screen.getByRole("button", { name: "Choose another file" }));
    await upload(user, "!Type:Bank\n", "big.qif");
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("The limit is 32 MB.");
    expect(alert).toHaveTextContent("PURSER_MAX_REQUEST_BYTES");
    expect(alert).not.toHaveTextContent("import-quicken");
  });

  it("a re-import that posts earlier expected rows says so on Review and Result", async () => {
    mockApi({
      "GET /accounts": ok([CHECKING]),
      "GET /categories": ok([]),
      "POST /import/qif/preview": ok({
        ...previewResponse([
          previewAccount({
            name: "Everyday Checking",
            mapped: { id: "a-1", path: "assets.everyday_checking", type: "checking" },
            counts: counts({ in_file: 3, skipped_dedup: 1, promoted: 2 }),
          }),
        ]),
        suggested_request: { account_map: { "Everyday Checking": "assets.everyday_checking" }, category_map: {}, account_options: {} },
      }),
      "POST /import/qif": ok(importResult({ promoted: 2, per_account: {} })),
    });
    const { user } = renderPage();
    await upload(user, "!Type:Bank\n", "checking-2026.qif");
    await user.click(await screen.findByRole("button", { name: "Post 2 rows" }));
    expect(await screen.findByRole("heading", { name: "Posted 2 transactions already in Purser" })).toBeInTheDocument();
  });

  it("names the tags a file brings, the person's own apart, and the first five of many", async () => {
    const tag = (name: string, transactions: number, created = true) => ({ name, transactions, created });
    mockApi({
      "GET /accounts": ok([CHECKING]),
      "GET /categories": ok([]),
      "POST /import/qif/preview": ok({
        ...previewResponse([
          previewAccount({
            name: "Everyday Checking",
            mapped: { id: "a-1", path: "assets.everyday_checking", type: "checking" },
            counts: counts({ in_file: 9, would_import: 9 }),
          }),
        ]),
        new_transactions: 9,
        warnings: [{ code: "tags_not_found", count: 1, message: "Tags were not found." }],
        tags: [tag("A", 1), tag("B", 2), tag("C", 3), tag("D", 4), tag("E", 5), tag("F", 6), tag("Work", 1200, false), tag("Birthday", 1, false)],
        suggested_request: { account_map: { "Everyday Checking": "assets.everyday_checking" }, category_map: {}, account_options: {} },
      }),
    });
    const { user } = renderPage();
    await upload(user, "!Type:Bank\n", "checking-2026.qif");
    expect(
      await screen.findByText("New tags: A on 1 transaction, B on 2, C on 3, D on 4, E on 5 and 1 more."),
    ).toBeInTheDocument();
    expect(screen.getByText("Tags you have: Work on 1,200 new transactions, Birthday on 1.")).toBeInTheDocument();
    expect(screen.getByText("Tags were not found.")).toBeInTheDocument();
  });

  it("says when a file holds nothing new", async () => {
    mockApi({
      "GET /accounts": ok([CHECKING]),
      "GET /categories": ok([]),
      "POST /import/qif/preview": ok({
        ...previewResponse([
          previewAccount({
            name: "Everyday Checking",
            mapped: { id: "a-1", path: "assets.everyday_checking", type: "checking" },
            counts: counts({ in_file: 3, skipped_dedup: 3 }),
          }),
        ]),
        suggested_request: {
          account_map: { "Everyday Checking": "assets.everyday_checking" },
          category_map: {},
          account_options: {},
        },
      }),
    });
    const { user } = renderPage();
    await upload(user, "!Type:Bank\n", "checking-2026.qif");
    expect(await screen.findByText("Nothing new in this file")).toBeInTheDocument();
    expect(screen.getByText(/All 3 transactions are/)).toBeInTheDocument();
  });
});
