import { screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { apiMock, mockApi, ok } from "../../test/api";
import { configOut } from "../../test/fixtures";
import { renderWithProviders } from "../../test/render";
import { ConnectFeedStep } from "./ConnectFeedStep";

// `connect` is useFeedConnection's (its API calls are covered there); here it
// is a stand-in so the step's own wiring is what's under test.
describe("ConnectFeedStep", () => {
  beforeEach(() => mockApi({ "GET /config": ok(configOut()) }));

  it("connects with the trimmed setup token, then moves on", async () => {
    const connect = vi.fn(async () => {});
    const onConnected = vi.fn();
    const { user } = renderWithProviders(
      <ConnectFeedStep connect={connect} onConnected={onConnected} onSkip={vi.fn()} />,
    );

    await user.type(screen.getByRole("textbox"), "  synthetic-setup-token  ");
    await user.click(screen.getByRole("button", { name: "Connect & fetch" }));

    await waitFor(() => expect(onConnected).toHaveBeenCalledOnce());
    expect(connect).toHaveBeenCalledWith("synthetic-setup-token");
  });

  it("shows progress while connecting, then the reason it failed", async () => {
    let rejectConnect: (e: Error) => void = () => {};
    const connect = vi.fn(
      () => new Promise<void>((_, reject) => (rejectConnect = reject)),
    );
    const onConnected = vi.fn();
    const { user } = renderWithProviders(
      <ConnectFeedStep connect={connect} onConnected={onConnected} onSkip={vi.fn()} />,
    );

    await user.type(screen.getByRole("textbox"), "synthetic-setup-token");
    await user.click(screen.getByRole("button", { name: "Connect & fetch" }));
    expect(screen.getByRole("button", { name: "Connecting…" })).toBeDisabled();

    rejectConnect(new Error("setup token already claimed"));

    expect(await screen.findByText("setup token already claimed")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Connect & fetch" })).toBeEnabled();
    expect(onConnected).not.toHaveBeenCalled();
  });

  it("can be skipped without connecting", async () => {
    const connect = vi.fn(async () => {});
    const onSkip = vi.fn();
    const { user } = renderWithProviders(
      <ConnectFeedStep connect={connect} onConnected={vi.fn()} onSkip={onSkip} />,
    );

    await user.click(screen.getByRole("button", { name: "Skip for now" }));

    expect(onSkip).toHaveBeenCalledOnce();
    expect(connect).not.toHaveBeenCalled();
  });

  it("lists SimpleFIN as the choice that works and Plaid as coming soon, with nothing to click", async () => {
    renderWithProviders(<ConnectFeedStep connect={vi.fn()} onConnected={vi.fn()} onSkip={vi.fn()} />);

    expect(screen.getByRole("heading", { level: 3, name: "SimpleFIN" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Connect & fetch" })).toBeInTheDocument();
    const plaid = await screen.findByRole("region", { name: "Plaid, coming soon" });
    expect(within(plaid).getByText("Coming soon")).toBeInTheDocument();
    expect(plaid.querySelectorAll("a, button, input, select, textarea, [tabindex]")).toHaveLength(0);
    const paths = [apiMock.GET, apiMock.POST].flatMap((m) => m.mock.calls.map(([path]) => String(path)));
    expect(paths.filter((path) => path.startsWith("/plaid"))).toEqual([]);
  });

  it("points to Settings for Plaid when the server has it on", async () => {
    mockApi({ "GET /config": ok(configOut({}, { plaid_enabled: true })) });
    renderWithProviders(<ConnectFeedStep connect={vi.fn()} onConnected={vi.fn()} onSkip={vi.fn()} />);

    const where = await screen.findByText("Settings → Connections");
    expect(where.closest("p")).toHaveTextContent(/^Add your Plaid keys and link an institution in Settings → Connections/);
    expect(screen.getByRole("heading", { level: 3, name: "Plaid" })).toBeInTheDocument();
    expect(screen.queryByText("Coming soon")).not.toBeInTheDocument();
  });

  it("puts Skip for now below the providers, after Connect & fetch in tab order", async () => {
    const { user } = renderWithProviders(
      <ConnectFeedStep connect={vi.fn()} onConnected={vi.fn()} onSkip={vi.fn()} />,
    );
    const skip = screen.getByRole("button", { name: "Skip for now" });
    expect(screen.getByRole("region", { name: "SimpleFIN" })).not.toContainElement(skip);
    const plaid = await screen.findByRole("region", { name: "Plaid, coming soon" });
    expect(plaid.compareDocumentPosition(skip) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();

    await user.click(screen.getByLabelText("Setup token"));
    await user.tab();
    expect(screen.getByRole("button", { name: "Connect & fetch" })).toHaveFocus();
    await user.tab();
    expect(skip).toHaveFocus();
  });
});
