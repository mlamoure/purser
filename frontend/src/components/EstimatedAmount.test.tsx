import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { shownText, spokenText } from "../test/a11y";
import { closeTip, focusTip, hoverTip, openTip } from "../test/tooltip";
import { EstimateText, EstimatedAmount } from "./EstimatedAmount";
import { TooltipProvider } from "./Tooltip";

describe("EstimatedAmount (#556)", () => {
  it("shows ≈ −$95.00 and is heard as estimated −$95.00", () => {
    render(
      <table>
        <tbody>
          <tr>
            <td>
              <EstimatedAmount value="-95.0000" />
            </td>
          </tr>
        </tbody>
      </table>,
    );
    // The cell's accessible name leaves the aria-hidden mark out.
    const cell = screen.getByRole("cell", { name: "estimated −$95.00" });
    expect(shownText(cell)).toBe("≈ −$95.00");
    expect(spokenText(cell)).toBe("estimated −$95.00");
    expect(spokenText(cell)).not.toMatch(/≈|approximately|~/);
  });

  it("keeps the formatter's rendering: currency, positive amounts, no minus on zero", () => {
    const { container, rerender } = render(<EstimatedAmount value="1200" currency="EUR" />);
    expect(shownText(container)).toBe("≈ €1,200.00");
    rerender(<EstimatedAmount value="-0.001" />);
    expect(shownText(container)).toBe("≈ $0.00");
    rerender(<EstimatedAmount value={null} />);
    expect(container.textContent).toBe("—"); // a missing amount is not marked
  });
});

describe("Where an estimate comes from (#1901)", () => {
  const source = "Average of the last 6 statements";
  const row = (onClick = () => {}) => (
    <TooltipProvider>
      <div onClick={onClick}>
        <EstimatedAmount value="-95.0000" source={source} />
      </div>
    </TooltipProvider>
  );
  const amount = (container: HTMLElement) => container.querySelector<HTMLElement>('[tabindex="0"]')!;

  it("says so on pointing and on focus", async () => {
    const { container } = render(row());
    expect(await hoverTip(amount(container))).toHaveTextContent(source);
    await closeTip();
    expect(await focusTip(amount(container))).toHaveTextContent(source);
    expect(amount(container)).toHaveAccessibleDescription(source);
  });

  it("says so on a tap, which does nothing to the row under it", async () => {
    const opened = vi.fn();
    const { container } = render(row(opened));
    await userEvent.setup().pointer([{ keys: "[TouchA]", target: amount(container) }]);
    expect(openTip()).toHaveTextContent(source);
    expect(opened).not.toHaveBeenCalled();
  });

  it("is plain text when the server sends no words", () => {
    const { container } = render(<EstimatedAmount value="-95.0000" source={null} />);
    expect(amount(container)).toBeNull();
  });
});

describe("EstimateText (#556)", () => {
  it("reads a server headline's mark as estimated", () => {
    const { container } = render(<EstimateText text={"Electric: monthly ≈ −95.00 on Checking"} />);
    expect(shownText(container)).toBe("Electric: monthly ≈ −95.00 on Checking");
    expect(spokenText(container)).toBe("Electric: monthly estimated −95.00 on Checking");
  });

  it("leaves text without an estimate as it is", () => {
    const { container } = render(<EstimateText text="Gym: monthly -15.99 on Checking" />);
    expect(container.innerHTML).toBe("Gym: monthly -15.99 on Checking");
  });
});
