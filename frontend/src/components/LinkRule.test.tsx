import { screen, waitFor } from "@testing-library/react";
import { Route, Routes, useLocation } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";
import { apiMock, mockApi, ok } from "../test/api";
import { linkPreview } from "../test/fixtures";
import { renderWithProviders } from "../test/render";
import { LinkRuleOptions } from "./LinkRule";

const PREVIEW = "POST /matching/link-preview";

function Where() {
  return <p data-testid="where">{useLocation().pathname + useLocation().search}</p>;
}

function render(onLink = vi.fn().mockResolvedValue(null)) {
  const view = renderWithProviders(
    <Routes>
      <Route
        path="*"
        element={
          <>
            <LinkRuleOptions ids={["t-out", "t-in"]} label="Link" busy={false} onLink={onLink} />
            <Where />
          </>
        }
      />
    </Routes>,
  );
  return { ...view, onLink };
}

describe("LinkRuleOptions: Link these automatically from now on (decision 241)", () => {
  it("is off for a first link, and links with no rule", async () => {
    mockApi({ [PREVIEW]: ok(linkPreview()) });
    const { user, onLink } = render();
    const box = await screen.findByRole("checkbox", { name: /Link these automatically from now on/ });
    expect(box).not.toBeChecked();
    expect(screen.getByText(/when a side's payee is "EXAMPLE GYM"/)).toBeInTheDocument();
    expect(screen.queryByRole("checkbox", { name: /earlier/ })).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Link" }));
    expect(onLink).toHaveBeenCalledWith({ create_rule: false, link_earlier: false, confirm_links: null });
  });

  it("is on when the pattern repeats, says why, and links the N earlier ones on request", async () => {
    mockApi({
      [PREVIEW]: ok(
        linkPreview({ repeats: true, earlier: 3, later: 1, reason: { linked_before: 1, would_link: 3 } }),
      ),
    });
    const { user, onLink } = render();
    const box = await screen.findByRole("checkbox", { name: /Link these automatically from now on/ });
    expect(box).toBeChecked();
    expect(screen.getByText("You've linked this 2 times; it would link 3 more pairs now.")).toBeInTheDocument();
    expect(screen.getByText(/It also covers 1 later pair, which the next sync links/)).toBeInTheDocument();
    // N = 3 counts the later one too: the opt-in names the 2 before the pair.
    const earlier = screen.getByRole("checkbox", {
      name: "Also link the 2 earlier ones (and the 1 later one) now",
    });
    expect(earlier).not.toBeChecked();
    await user.click(earlier);
    await user.click(screen.getByRole("button", { name: "Link" }));
    expect(onLink).toHaveBeenCalledWith({ create_rule: true, link_earlier: true, confirm_links: 3 });
  });

  it("says later pairs are offered as cards under Recommend, and offers no opt-in without earlier ones", async () => {
    mockApi({
      [PREVIEW]: ok(linkPreview({ repeats: true, earlier: 1, later: 1, automatic: false, reason: { linked_before: 1, would_link: 1 } })),
    });
    render();
    expect(await screen.findByText(/offered to you as cards \(your matching option is Recommend\)/)).toBeInTheDocument();
    expect(screen.queryByRole("checkbox", { name: /earlier/ })).not.toBeInTheDocument();
  });

  it("says under Recommend that ticking the earlier ones links the later ones now too", async () => {
    mockApi({
      [PREVIEW]: ok(linkPreview({ repeats: true, earlier: 3, later: 1, automatic: false, reason: { linked_before: 1, would_link: 3 } })),
    });
    const { user, onLink } = render();
    expect(await screen.findByText(/offered to you as cards/)).toBeInTheDocument();
    await user.click(screen.getByRole("checkbox", { name: "Also link the 2 earlier ones (and the 1 later one) now" }));
    await user.click(screen.getByRole("button", { name: "Link" }));
    expect(onLink).toHaveBeenCalledWith({ create_rule: true, link_earlier: true, confirm_links: 3 });
  });

  it("names a rule that already covers the pair instead of offering a second", async () => {
    mockApi({
      [PREVIEW]: ok(
        linkPreview({ covered_by: { id: "r-7", state: "disabled", sentence: "Link transfers between Checking and Example Card" } }),
      ),
    });
    render();
    expect(await screen.findByText(/A paused rule covers these: Link transfers between Checking and Example Card/)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Edit or resume" })).toHaveAttribute("href", "/settings/rules?rule=r-7");
    expect(screen.queryByRole("checkbox")).not.toBeInTheDocument();
  });

  it("counts a rule of the whole pair only once its box is ticked", async () => {
    mockApi({
      [PREVIEW]: (init) =>
        ok(
          (init.body as { counts: boolean }).counts
            ? linkPreview({ earlier: 2, later: 0 })
            : linkPreview({ earlier: null, later: null }),
        ),
    });
    const { user } = render();
    const box = await screen.findByRole("checkbox", { name: /Link these automatically from now on/ });
    expect(apiMock.POST).toHaveBeenCalledTimes(1);
    await user.click(box);
    expect(await screen.findByRole("checkbox", { name: "Also link the 2 earlier ones now" })).toBeInTheDocument();
    expect(apiMock.POST).toHaveBeenCalledWith("/matching/link-preview", {
      body: { transaction_ids: ["t-out", "t-in"], counts: true },
    });
  });

  it("Adjust… links with the rule and opens it in Settings, Rules", async () => {
    mockApi({ [PREVIEW]: ok(linkPreview()) });
    const { user, onLink } = render(vi.fn().mockResolvedValue("r-new"));
    await user.click(await screen.findByRole("button", { name: "Adjust…" }));
    expect(onLink).toHaveBeenCalledWith({ create_rule: true, link_earlier: false, confirm_links: null });
    await waitFor(() => expect(screen.getByTestId("where")).toHaveTextContent("/settings/rules?rule=r-new"));
  });
});
