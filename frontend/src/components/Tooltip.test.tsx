import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import axe from "axe-core";
import { afterEach, describe, expect, it, vi } from "vitest";
import css from "../index.css?raw";
import { DetailCard, Explainer, HOVER_OPEN_MS, Hint, TooltipProvider } from "./Tooltip";
import { Badge, Button } from "./ui";

const mouse = { pointerType: "mouse" };

/** The open tooltip's element (chip or card), whatever its role. */
const openTip = () => document.querySelector<HTMLElement>("[data-radix-popper-content-wrapper] > *");

function renderTips() {
  return render(
    <TooltipProvider>
      <main>
        <Hint text="Purser linked the two bank transactions of this transfer">
          <Button>auto-linked</Button>
        </Hint>
        <Hint text="You edited this occurrence; the rule leaves it alone">
          <Button>pinned</Button>
        </Hint>
        <Explainer
          focusable
          name="Starting balance"
          body="What the account held before its first transaction. It is neither spending nor income."
          action="To correct the account's balance, reconcile it to a statement."
        >
          <span>Starting balance</span>
        </Explainer>
        <Explainer focusable announced name="Expected" body="Not in the balance yet">
          <Badge>
            Expected<span className="sr-only">: Not in the balance yet</span>
          </Badge>
        </Explainer>
        <DetailCard focusable card={<span>Split into 2 lines</span>}>
          <span>
            Groceries +1<span className="sr-only">. Split: Groceries -$120.00; Household -$60.00</span>
          </span>
        </DetailCard>
      </main>
    </TooltipProvider>,
  );
}

afterEach(() => {
  vi.useRealTimers();
});

describe("Tooltip (#1114)", () => {
  it("opens a Hint after the pointer rests 300 ms, and the next one at once", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    renderTips();
    const linked = screen.getByRole("button", { name: "auto-linked" });
    fireEvent.pointerMove(linked, mouse);
    act(() => vi.advanceTimersByTime(HOVER_OPEN_MS - 1));
    expect(openTip()).toBeNull();
    act(() => vi.advanceTimersByTime(1));
    await waitFor(() => expect(openTip()).toHaveTextContent("Purser linked the two bank transactions of this transfer"));
    // A dark chip: the foreground colour behind the background colour.
    expect(openTip()).toHaveClass("bg-foreground", "text-background", "text-xs", "font-medium", "max-w-60");
    expect(openTip()).toHaveClass("tooltip-in");
    // Its words describe the button while it is open.
    expect(linked).toHaveAccessibleDescription("Purser linked the two bank transactions of this transfer");

    // Moving on to another tooltip soon after opens it with no delay.
    fireEvent.pointerLeave(linked, mouse);
    fireEvent.pointerMove(document.body, { ...mouse, clientX: 500, clientY: 500 });
    await waitFor(() => expect(openTip()).toBeNull());
    fireEvent.pointerMove(screen.getByRole("button", { name: "pinned" }), mouse);
    expect(openTip()).toHaveTextContent("You edited this occurrence; the rule leaves it alone");
  });

  it("stays open while the pointer is on it, and closes when the pointer leaves both", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    renderTips();
    const linked = screen.getByRole("button", { name: "auto-linked" });
    fireEvent.pointerMove(linked, mouse);
    act(() => vi.advanceTimersByTime(HOVER_OPEN_MS));
    const tip = await waitFor(() => openTip()!);
    fireEvent.pointerLeave(linked, mouse);
    fireEvent.pointerMove(tip, mouse);
    act(() => vi.advanceTimersByTime(HOVER_OPEN_MS * 3));
    expect(openTip()).not.toBeNull();
    fireEvent.pointerLeave(tip, mouse);
    fireEvent.pointerMove(document.body, { ...mouse, clientX: 500, clientY: 500 });
    await waitFor(() => expect(openTip()).toBeNull());
  });

  it("opens on keyboard focus at once and closes with Escape", async () => {
    const user = userEvent.setup();
    renderTips();
    await user.tab();
    expect(screen.getByRole("button", { name: "auto-linked" })).toHaveFocus();
    await waitFor(() => expect(openTip()).toHaveTextContent("Purser linked the two bank transactions of this transfer"));
    await user.keyboard("{Escape}");
    await waitFor(() => expect(openTip()).toBeNull());
  });

  it("makes a trigger that is not a control reachable by Tab", async () => {
    const user = userEvent.setup();
    renderTips();
    await user.tab();
    await user.tab();
    await user.tab();
    const label = screen.getByText("Starting balance", { selector: "main span" });
    expect(label).toHaveFocus();
    expect(label).toHaveAttribute("tabindex", "0");
    expect(label).toHaveClass("focus-visible:ring-2");
  });

  it("shows an Explainer's name, body and what to do, and describes its trigger with them once", async () => {
    renderTips();
    const label = screen.getByText("Starting balance");
    act(() => label.focus());
    const tip = await waitFor(() => openTip()!);
    expect(tip).toHaveClass("w-72", "bg-card", "border-border", "rounded-lg");
    const parts = [...tip.children].filter((c) => c.getAttribute("role") !== "tooltip");
    expect(parts.map((c) => c.textContent)).toEqual([
      "Starting balance",
      "What the account held before its first transaction. It is neither spending nor income.",
      "To correct the account's balance, reconcile it to a statement.",
    ]);
    expect(parts[0]).toHaveClass("font-semibold");
    expect(parts[2]).toHaveClass("text-muted-foreground");
    expect(label).toHaveAccessibleDescription(
      "Starting balance. What the account held before its first transaction. It is neither spending nor income. To correct the account's balance, reconcile it to a statement.",
    );
  });

  it("keeps a tooltip visual when its trigger already says the words", async () => {
    renderTips();
    const badge = screen.getByText("Expected");
    act(() => badge.focus());
    const tip = await waitFor(() => openTip()!);
    expect(tip).toHaveAttribute("aria-hidden", "true");
    expect(badge).not.toHaveAttribute("aria-describedby");
    expect(badge).toHaveAccessibleName("");
    expect(badge).toHaveTextContent("Expected: Not in the balance yet");
  });

  it("shows a Detail card as the wider card, visual only", async () => {
    renderTips();
    const cell = screen.getByText("Groceries +1");
    act(() => cell.focus());
    const tip = await waitFor(() => openTip()!);
    expect(tip).toHaveClass("w-[348px]", "bg-card", "rounded-lg");
    expect(tip).toHaveTextContent("Split into 2 lines");
    expect(tip).toHaveAttribute("aria-hidden", "true");
    expect(cell).not.toHaveAttribute("aria-describedby");
  });

  it("shows a switched-off button's reason on hover and on focus; a click does nothing", async () => {
    const onClick = vi.fn();
    const user = userEvent.setup();
    const reason = "Tick at least one split entry and one bank transaction";
    const { rerender } = render(
      <TooltipProvider>
        <Button disabled disabledReason={reason} onClick={onClick}>
          Preview
        </Button>
      </TooltipProvider>,
    );
    const button = screen.getByRole("button", { name: "Preview" });
    // aria-disabled, not disabled: it keeps the pointer and Tab.
    expect(button).not.toBeDisabled();
    expect(button).toHaveAttribute("aria-disabled", "true");
    expect(button).toHaveClass("aria-disabled:opacity-50", "aria-disabled:cursor-not-allowed");
    fireEvent.pointerMove(button, mouse);
    await waitFor(() => expect(openTip()).toHaveTextContent(reason));
    await user.click(button);
    expect(onClick).not.toHaveBeenCalled();
    await user.keyboard("{Escape}");
    await waitFor(() => expect(openTip()).toBeNull());
    await user.tab({ shift: true });
    await user.tab();
    expect(button).toHaveFocus();
    await waitFor(() => expect(openTip()).toHaveTextContent(reason));
    expect(button).toHaveAccessibleDescription(reason);
    await user.keyboard("{Enter}");
    expect(onClick).not.toHaveBeenCalled();

    // Switched on, it is a plain button again; disabled with no reason, a
    // natively disabled one.
    rerender(
      <TooltipProvider>
        <Button disabledReason={reason} onClick={onClick}>
          Preview
        </Button>
        <Button disabled>Match</Button>
      </TooltipProvider>,
    );
    const on = screen.getByRole("button", { name: "Preview" });
    expect(on).not.toHaveAttribute("aria-disabled");
    await user.click(on);
    expect(onClick).toHaveBeenCalledTimes(1);
    expect(screen.getByRole("button", { name: "Match" })).toBeDisabled();
  });

  it("appears without motion when the person asks for reduced motion", () => {
    const rule = /@media \(prefers-reduced-motion: reduce\) \{\s*\.tooltip-in \{\s*animation: none;/;
    expect(css).toMatch(rule);
  });

  it("has no axe violations with a Hint, an Explainer and a Detail card open", async () => {
    renderTips();
    for (const trigger of [
      screen.getByRole("button", { name: "auto-linked" }),
      screen.getByText("Starting balance"),
      screen.getByText("Expected"),
      screen.getByText("Groceries +1"),
    ]) {
      act(() => trigger.focus());
      await waitFor(() => expect(openTip()).not.toBeNull());
      // A tooltip is portalled to the body, outside the page's landmarks, as
      // Radix's other popups are; axe's best-practice "region" rule does not
      // exempt it.
      const result = await axe.run(document.body, {
        rules: { "color-contrast": { enabled: false }, region: { enabled: false } },
      });
      expect(result.violations.map((v) => `${v.id}: ${v.nodes.map((n) => n.target).join(", ")}`)).toEqual([]);
    }
  });
});

describe("no browser tooltip (#1114, decision 210)", () => {
  // Every non-test component and page, as text.
  const sources = import.meta.glob(["../**/*.tsx", "!../**/*.test.tsx", "!../test/**"], {
    query: "?raw",
    import: "default",
    eager: true,
  }) as Record<string, string>;
  // Components whose `title` prop is a heading they render, not the DOM's
  // tooltip attribute.
  const HEADINGS = new Set(["PageHeader", "Panel", "SplitCardBody", "TrendChart"]);

  it("leaves no DOM `title` and no SVG <title> in frontend/src", () => {
    const offenders = Object.entries(sources).flatMap(([file, text]) =>
      [...text.matchAll(/<title[\s>]|(?<![\w.])title=/g)].flatMap((m) => {
        // The element a `title=` belongs to: the nearest tag opened before it.
        const tag = [...text.slice(0, m.index).matchAll(/<([A-Za-z][\w.]*)/g)].pop()?.[1];
        if (m[0].startsWith("title=") && tag && HEADINGS.has(tag)) return [];
        const line = text.slice(0, m.index).split("\n").length;
        const path = `src/${file.replace(/^\.\//, "components/").replace(/^\.\.\//, "")}`;
        return [`${path}:${line}: ${m[0].trim()} — use Hint, Explainer or DetailCard from components/Tooltip.tsx`];
      }),
    );
    expect(Object.keys(sources).length).toBeGreaterThan(50);
    expect(offenders).toEqual([]);
  });
});
