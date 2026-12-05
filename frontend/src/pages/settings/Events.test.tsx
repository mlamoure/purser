import { screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { mockApi, ok } from "../../test/api";
import { configOut } from "../../test/fixtures";
import { renderWithProviders } from "../../test/render";
import Events from "./Events";

function routes() {
  mockApi({
    "GET /config": ok(configOut()),
    "GET /events/subscriptions": ok([]),
    "GET /events/callback-requests": ok([]),
    "GET /webhooks": ok([]),
    "GET /webhooks/event-types": ok([]),
  });
}

/** The words of an element, spaces collapsed, for comparing what it says. */
function words(el: Element): string {
  return (el.textContent ?? "").replace(/\s+/g, " ").trim();
}

describe("Settings, events: one introduction above both ways (#1052)", () => {
  it("says what is common once, above the cards, and names both ways by their titles", async () => {
    routes();
    renderWithProviders(<Events />);

    const subscriptions = await screen.findByRole("heading", { name: "Event subscriptions" });
    const webhooks = screen.getByRole("heading", { name: "Webhooks" });
    const intro = screen.getByText(/An event is something that happens in your ledger/).parentElement!;

    // The introduction comes before both cards.
    expect(intro.compareDocumentPosition(subscriptions) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(intro.compareDocumentPosition(webhooks) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    // It says what tells the two apart, under the cards' own titles.
    expect(words(intro)).toMatch(/Event subscriptions are set up by an agent, through its token/);
    expect(words(intro)).toMatch(/Webhooks are set up by you, on this page/);
    // Polling and what a delivery carries are said here, once.
    expect(words(intro)).toMatch(/needs nothing set up and is not listed here/);
    expect(words(intro)).toMatch(/amounts, dates and accounts/);

    const page = words(document.body);
    expect(page.match(/what has happened since it last asked/g)).toHaveLength(1);
    expect(page.match(/amounts, dates and accounts/g)).toHaveLength(1);
    expect(page).not.toMatch(/Polling is on|Webhook subscriptions|webhook subscription/);
  });

  it("keeps each card's own explanation to at most three sentences", async () => {
    routes();
    renderWithProviders(<Events />);

    for (const title of ["Event subscriptions", "Webhooks"]) {
      const heading = await screen.findByRole("heading", { name: title });
      const explanation = heading.nextElementSibling!;
      expect(explanation.tagName).toBe("P");
      const sentences = words(explanation).split(/(?<=\.)\s+/).filter(Boolean);
      expect(sentences.length).toBeLessThanOrEqual(3);
    }
  });
});
