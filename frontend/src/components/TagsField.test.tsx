import { useState } from "react";
import { screen, waitFor, within } from "@testing-library/react";
import axe from "axe-core";
import { describe, expect, it, vi } from "vitest";
import type { TagBrief } from "../lib/tags";
import { apiMock, fail, mockApi, ok } from "../test/api";
import { brief, tagOut } from "../test/fixtures";
import { renderWithProviders } from "../test/render";
import { TagsField } from "./TagsField";

const MAINE = tagOut("Maine 2026", { description: "The summer trip" });
const MAIN = tagOut("Main");
const GIFT = tagOut("Gift", { color: "pink" });
const LIST = { "GET /tags": ok([MAINE, MAIN, GIFT]) };

function Form({ initial = [], onSubmit = () => {} }: { initial?: TagBrief[]; onSubmit?: () => void }) {
  const [tags, setTags] = useState<readonly TagBrief[]>(initial);
  return (
    <form onSubmit={(e) => { e.preventDefault(); onSubmit(); }}>
      <TagsField label="Tags" value={tags} onChange={setTags} />
      <output>{tags.map((t) => t.name).join("|")}</output>
      <button type="submit">Save</button>
    </form>
  );
}

const field = () => screen.getByRole("combobox", { name: "Tags" });
const names = () => within(screen.getByRole("listbox")).getAllByRole("option").map((o) => o.textContent);
const value = () => screen.getByRole("status").textContent;

describe("TagsField (#1728)", () => {
  it("lists the tags it does not have, with their descriptions, and takes one by click", async () => {
    mockApi(LIST);
    const { user } = renderWithProviders(<Form initial={[brief(GIFT)]} />);
    expect(apiMock.GET).not.toHaveBeenCalled();
    await user.click(field());
    await screen.findByRole("listbox", { name: "Tags" });
    expect(names()).toEqual(["Maine 2026The summer trip", "Main"]);
    expect(field()).toHaveAttribute("aria-controls", screen.getByRole("listbox").id);
    await user.click(screen.getByRole("option", { name: /Maine 2026/ }));
    expect(value()).toBe("Gift|Maine 2026");
    expect(field()).toHaveAccessibleDescription("Gift, Maine 2026");
    expect(screen.queryByRole("listbox")).not.toBeInTheDocument();
  });

  it("takes the exact name first with Enter, and never sends the form while there is text", async () => {
    mockApi(LIST);
    const onSubmit = vi.fn();
    const { user } = renderWithProviders(<Form onSubmit={onSubmit} />);
    await user.type(field(), "main");
    await screen.findByRole("listbox");
    expect(names()).toEqual(["Main", "Maine 2026The summer trip"]);
    await user.keyboard("{ArrowDown}{Enter}");
    expect(value()).toBe("Maine 2026");
    expect(onSubmit).not.toHaveBeenCalled();
    await user.keyboard("{Enter}");
    expect(onSubmit).toHaveBeenCalledTimes(1);
  });

  it("creates the tag typed when none has that name", async () => {
    mockApi({ ...LIST, "POST /tags": ok(tagOut("Work expense")) });
    const { user } = renderWithProviders(<Form />);
    await user.type(field(), " Work expense");
    await user.click(await screen.findByRole("option", { name: "Create “Work expense”" }));
    await waitFor(() => expect(value()).toBe("Work expense"));
    expect(apiMock.POST).toHaveBeenCalledWith("/tags", { body: { name: "Work expense" } });
  });

  it("keeps the text and says why when the tag cannot be created", async () => {
    mockApi({ ...LIST, "POST /tags": fail(422, "A tag's name is at most 60 characters.") });
    const { user } = renderWithProviders(<Form />);
    await user.type(field(), "Too long");
    await user.click(await screen.findByRole("option", { name: /^Create/ }));
    expect(await screen.findByText("A tag's name is at most 60 characters.")).toBeInTheDocument();
    expect(field()).toHaveValue("Too long");
  });

  it("takes a full name as the focus leaves, and stops the form on anything else", async () => {
    mockApi(LIST);
    const onSubmit = vi.fn();
    const { user } = renderWithProviders(<Form onSubmit={onSubmit} />);
    await user.type(field(), "gift");
    await screen.findByRole("listbox");
    await user.keyboard("{Escape}");
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(value()).toBe("Gift");
    onSubmit.mockClear();
    await user.type(field(), "mai");
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(onSubmit).not.toHaveBeenCalled();
    expect(field()).toBeInvalid();
  });

  it("removes a tag with its button, or the last with Backspace, and has no accessibility violations", async () => {
    mockApi(LIST);
    const { user, container } = renderWithProviders(<Form initial={[brief(MAINE), brief(MAIN), brief(GIFT)]} />);
    await user.click(screen.getByRole("button", { name: "Remove Main" }));
    expect(value()).toBe("Maine 2026|Gift");
    expect(field()).toHaveFocus();
    await user.keyboard("{Backspace}");
    expect(value()).toBe("Maine 2026");
    await user.keyboard("{ArrowDown}");
    await screen.findByRole("listbox");
    const results = await axe.run(container, { rules: { "color-contrast": { enabled: false } } });
    expect(results.violations.map((v) => v.id)).toEqual([]);
  });
});
