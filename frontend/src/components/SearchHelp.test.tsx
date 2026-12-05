import type { ReactElement } from "react";
import { render as rtlRender, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import { hoverTip } from "../test/tooltip";
import { SearchHelp } from "./SearchHelp";
import { TooltipProvider } from "./Tooltip";

const render = (ui: ReactElement) => rtlRender(ui, { wrapper: TooltipProvider });

describe("SearchHelp", () => {
  it("opens the syntax from its button", async () => {
    const user = userEvent.setup();
    render(<SearchHelp />);
    const toggle = screen.getByLabelText("Search syntax");
    expect(toggle.closest("details")).not.toHaveAttribute("open");
    await user.click(toggle);
    expect(toggle.closest("details")).toHaveAttribute("open");
    expect(screen.getByText("payee:costco")).toBeVisible();
    expect(screen.getByText("amount:>100")).toBeVisible();
    expect(screen.getByText(/Every part must match/)).toBeVisible();
  });

  it("names its ? button in a Hint, which its label already says (#1114)", async () => {
    render(<SearchHelp />);
    const toggle = screen.getByLabelText("Search syntax");
    expect(toggle).not.toHaveAttribute("title");
    const tip = await hoverTip(toggle);
    expect(tip).toHaveTextContent("Search syntax");
    expect(tip).toHaveAttribute("aria-hidden", "true");
  });

  it("documents is:needs-review, not the retired review terms (#694)", async () => {
    const user = userEvent.setup();
    render(<SearchHelp />);
    await user.click(screen.getByLabelText("Search syntax"));
    expect(screen.getByText("is:needs-review")).toBeVisible();
    expect(screen.getByText(/no category, or a reconciliation adjustment/)).toBeVisible();
    expect(screen.queryByText(/is:unreviewed|is:reviewed/)).not.toBeInTheDocument();
  });
});
