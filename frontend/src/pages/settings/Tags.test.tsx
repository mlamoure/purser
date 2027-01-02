import { screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { apiMock, fail, mockApi, ok } from "../../test/api";
import { tagOut } from "../../test/fixtures";
import { renderWithProviders } from "../../test/render";
import Tags from "./Tags";

const MAINE = tagOut("Maine 2026", { description: "The summer trip", count: 1204 });
const GIFT = tagOut("Gift", { color: "pink", count: 1 });
const WORK = tagOut("Work", { count: 1, schedules: 2, rules: 1 });
const RULE = tagOut("Lake house", { rules: 1 });
const UNUSED = tagOut("Unused", { color: "grey" });
const LIST = { "GET /tags": ok([MAINE, GIFT, UNUSED]) };

const choose = async (user: ReturnType<typeof renderWithProviders>["user"], tag: string, item: string) => {
  await user.click(await screen.findByRole("button", { name: `More actions for ${tag}` }));
  await user.click(await screen.findByRole("menuitem", { name: item }));
};

describe("Settings -> Tags (#1728)", () => {
  it("lists the tags as the server orders them, each count a link to its transactions", async () => {
    mockApi(LIST);
    renderWithProviders(<Tags />);
    const rows = (await screen.findAllByRole("row")).slice(1);
    expect(rows.map((r) => within(r).getAllByRole("cell").slice(0, 3).map((c) => c.textContent))).toEqual([
      ["Maine 2026", "The summer trip", "1,204"],
      ["Gift", "", "1"],
      ["Unused", "", "0"],
    ]);
    expect(screen.getByRole("link", { name: "1,204 transactions with Maine 2026" })).toHaveAttribute(
      "href", "/transactions?tag=id-maine-2026",
    );
  });

  it("creates a tag, with no color unless one is chosen", async () => {
    mockApi({ "POST /tags": ok(tagOut("Camping")) });
    const { user } = renderWithProviders(<Tags />);
    expect(await screen.findByText("No tags yet.")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "New tag" }));
    const form = within(screen.getByRole("form", { name: "New tag" }));
    expect(form.getByLabelText("Name")).toHaveFocus();
    expect(form.getAllByRole("radio").map((r) => r.getAttribute("aria-label"))).toEqual([
      "Grey", "Blue", "Teal", "Green", "Olive", "Amber", "Rust", "Pink",
    ]);
    await user.type(form.getByLabelText("Name"), "Camping{Enter}");
    await waitFor(() =>
      expect(apiMock.POST).toHaveBeenCalledWith("/tags", { body: { name: "Camping", description: null } }),
    );
    await waitFor(() => expect(screen.queryByRole("form")).not.toBeInTheDocument());
  });

  it("edits a tag in its row, and keeps the form with the reason on a refusal", async () => {
    const refusal = "There is already a tag named “Gift”.";
    mockApi({ ...LIST, "PATCH /tags/{tag_id}": fail(409, refusal) });
    const { user } = renderWithProviders(<Tags />);
    await choose(user, "Maine 2026", "Edit…");
    const form = within(screen.getByRole("form", { name: "Edit Maine 2026" }));
    expect(form.getByRole("radio", { name: "Teal" })).toBeChecked();
    await user.clear(form.getByLabelText("Name"));
    await user.type(form.getByLabelText("Name"), "Gift");
    await user.click(form.getByRole("radio", { name: "Rust" }));
    await user.click(form.getByRole("button", { name: "Save" }));
    expect(await form.findByText(refusal)).toBeInTheDocument();
    expect(apiMock.PATCH).toHaveBeenCalledWith("/tags/{tag_id}", {
      params: { path: { tag_id: MAINE.id } },
      body: { name: "Gift", color: "rust", description: "The summer trip" },
    });
  });

  it("merges one tag into another, saying how many transactions change", async () => {
    mockApi({ ...LIST, "POST /tags/{tag_id}/merge": ok(MAINE) });
    const { user } = renderWithProviders(<Tags />);
    await choose(user, "Gift", "Merge into…");
    const form = within(screen.getByRole("form", { name: "Merge Gift into another tag" }));
    expect(form.getByRole("button", { name: "Merge" })).toBeDisabled();
    await user.selectOptions(form.getByRole("combobox"), "Maine 2026");
    expect(form.getByText("1 transaction gets Maine 2026. Gift is deleted.")).toBeInTheDocument();
    await user.click(form.getByRole("button", { name: "Merge" }));
    await waitFor(() =>
      expect(apiMock.POST).toHaveBeenCalledWith("/tags/{tag_id}/merge", {
        params: { path: { tag_id: GIFT.id } },
        body: { into: MAINE.id },
      }),
    );
  });

  it("says how many scheduled transactions and rules a tag is on too (#1728)", async () => {
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
    mockApi({ "GET /tags": ok([WORK, RULE]) });
    const { user } = renderWithProviders(<Tags />);
    await choose(user, "Work", "Delete…");
    expect(confirm).toHaveBeenLastCalledWith(
      "Delete “Work”? It comes off 1 transaction, 2 scheduled transactions and 1 rule. " +
        "A rule that does nothing else is deleted with it.",
    );
    await choose(user, "Work", "Merge into…");
    await user.selectOptions(screen.getByRole("combobox"), "Lake house");
    expect(
      screen.getByText("1 transaction, 2 scheduled transactions and 1 rule get Lake house. Work is deleted."),
    ).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Cancel" }));
    await choose(user, "Lake house", "Merge into…");
    await user.selectOptions(screen.getByRole("combobox"), "Work");
    expect(screen.getByText("1 rule gets Work. Lake house is deleted.")).toBeInTheDocument();
    confirm.mockRestore();
  });

  it("says how many transactions a tag comes off before it deletes it", async () => {
    const confirm = vi.spyOn(window, "confirm").mockReturnValueOnce(false).mockReturnValue(true);
    mockApi({ ...LIST, "DELETE /tags/{tag_id}": ok({ transactions: 1204, schedules: 0, rules: 0 }) });
    const { user } = renderWithProviders(<Tags />);
    await choose(user, "Maine 2026", "Delete…");
    expect(confirm).toHaveBeenLastCalledWith("Delete “Maine 2026”? It comes off 1,204 transactions.");
    expect(apiMock.DELETE).not.toHaveBeenCalled();
    await choose(user, "Unused", "Delete…");
    expect(confirm).toHaveBeenLastCalledWith("Delete “Unused”?");
    expect(apiMock.DELETE).toHaveBeenCalledWith("/tags/{tag_id}", { params: { path: { tag_id: UNUSED.id } } });
    confirm.mockRestore();
  });
});
