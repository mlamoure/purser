/** The sidebar's width: the handle, its limits and what is remembered (#1557). */
import { act, fireEvent, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { SIDEBAR_WIDTH_KEY } from "../lib/sidebarWidth";
import { mockApi, ok } from "../test/api";
import { renderWithProviders } from "../test/render";
import { AppShell } from "./Sidebar";

const handle = () => screen.getByRole("separator", { name: "Sidebar width" });
const stored = () => window.localStorage.getItem(SIDEBAR_WIDTH_KEY);

function windowWidth(px: number) {
  vi.stubGlobal("innerWidth", px);
  act(() => void window.dispatchEvent(new Event("resize")));
}

function renderShell() {
  mockApi({ "GET /accounts": ok([]) });
  return renderWithProviders(<AppShell><h1>Page</h1></AppShell>);
}

/** The width in pixels, as the handle says it and as the layout uses it. */
function expectWidth(px: number) {
  expect(handle()).toHaveAttribute("aria-valuenow", String(px));
  const shell = handle().parentElement!;
  expect(parseFloat(shell.style.getPropertyValue("--sidebar-width")) * 16).toBeCloseTo(px, 0);
}

beforeEach(() => {
  window.localStorage.clear();
  vi.stubGlobal("innerWidth", 1600);
  // jsdom has no pointer capture.
  HTMLElement.prototype.setPointerCapture = vi.fn();
});
afterEach(() => {
  window.localStorage.clear();
  delete (HTMLElement.prototype as Partial<HTMLElement>).setPointerCapture;
});

it("starts at the default and names its limits", () => {
  renderShell();
  expectWidth(272);
  expect(handle()).toHaveAttribute("aria-valuemin", "224");
  expect(handle()).toHaveAttribute("aria-valuemax", "480");
  expect(document.getElementById(handle().getAttribute("aria-controls")!)?.tagName).toBe("ASIDE");
});

it("follows a drag, stops at the limits and remembers the width", () => {
  const view = renderShell();
  fireEvent.pointerDown(handle(), { button: 0, clientX: 272 });
  fireEvent.pointerMove(handle(), { clientX: 352 });
  expectWidth(352);
  fireEvent.pointerMove(handle(), { clientX: 900 });
  expectWidth(480);
  fireEvent.pointerMove(handle(), { clientX: 10 });
  expectWidth(224);
  fireEvent.pointerMove(handle(), { clientX: 336 });
  fireEvent.lostPointerCapture(handle());
  // Released: the pointer passing over moves nothing.
  fireEvent.pointerMove(handle(), { clientX: 400 });
  expectWidth(336);

  view.unmount();
  renderShell();
  expectWidth(336);
});

it("moves by keyboard; Enter and a double-click restore the default", async () => {
  const user = userEvent.setup();
  renderShell();
  act(() => handle().focus());
  await user.keyboard("{ArrowRight}{ArrowRight}{ArrowLeft}");
  expectWidth(288);
  await user.keyboard("{End}");
  expectWidth(480);
  await user.keyboard("{Home}{ArrowLeft}");
  expectWidth(224);
  await user.keyboard("{Enter}");
  expectWidth(272);
  await user.keyboard("{End}");
  fireEvent.doubleClick(handle());
  expectWidth(272);
});

it("leaves the page its smallest desktop width, and gives the chosen width back", () => {
  window.localStorage.setItem(SIDEBAR_WIDTH_KEY, "30");
  renderShell();
  windowWidth(1024);
  expectWidth(272);
  windowWidth(1152);
  expectWidth(400);
  expect(handle()).toHaveAttribute("aria-valuemax", "400");
  // A click without a drag is not a new choice.
  fireEvent.pointerDown(handle(), { button: 0, clientX: 400 });
  fireEvent.pointerMove(handle(), { clientX: 400 });
  fireEvent.lostPointerCapture(handle());
  expect(stored()).toBe("30");
  windowWidth(1600);
  expectWidth(480);
});

it("uses the default for a bad stored value or blocked storage", () => {
  window.localStorage.setItem(SIDEBAR_WIDTH_KEY, "wide");
  const view = renderShell();
  expectWidth(272);
  view.unmount();
  const blocked = vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
    throw new Error("blocked");
  });
  renderShell();
  expectWidth(272);
  blocked.mockRestore();
});
