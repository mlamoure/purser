import { screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { apiMock, fail, mockApi, ok } from "../../test/api";
import { renderWithProviders } from "../../test/render";
import { CreateAdminStep, SETUP_CODE_COMMAND } from "./CreateAdminStep";

const KEY = { key: "synthetic-encryption-key", fingerprint: "fp-0011", acknowledged: false };
// Synthetic: the shape of a setup code, not one any instance issued.
const CODE = "TEST-C0DE-F0R-TEST";

async function submit(view: ReturnType<typeof renderWithProviders>, code = CODE) {
  // Reached by label: each label is bound to its input.
  await view.user.type(screen.getByLabelText("Setup code"), code);
  await view.user.type(screen.getByLabelText("Email"), "admin@example.test");
  await view.user.type(screen.getByLabelText("Password (8+ characters)"), "long-enough");
  await view.user.click(screen.getByRole("button", { name: "Create admin" }));
}

describe("CreateAdminStep", () => {
  it("creates the admin with the setup code, then hands over the encryption key to record", async () => {
    mockApi({
      "POST /auth/setup": ok({ status: "created" }, 201),
      "GET /auth/encryption-key": ok(KEY),
    });
    const onCreated = vi.fn();
    const view = renderWithProviders(<CreateAdminStep onCreated={onCreated} />);

    await submit(view);

    await waitFor(() => expect(onCreated).toHaveBeenCalledWith(KEY));
    expect(apiMock.POST).toHaveBeenCalledWith("/auth/setup", {
      body: { email: "admin@example.test", password: "long-enough", setup_code: CODE },
    });
  });

  it("asks for the setup code first and says where to find it", () => {
    mockApi({});
    renderWithProviders(<CreateAdminStep onCreated={vi.fn()} />);

    const code = screen.getByRole("textbox", { name: "Setup code" });
    expect(code).toBeRequired();
    // A code is typed or pasted as it is: no autofill, no spelling help.
    expect(code).toHaveAttribute("autocomplete", "off");
    expect(code).toHaveAttribute("spellcheck", "false");
    // The exact command, announced with the field.
    expect(code).toHaveAccessibleDescription(expect.stringContaining(SETUP_CODE_COMMAND));
    expect(SETUP_CODE_COMMAND).toBe("docker compose logs purser | grep setup_code");
    expect(code).toHaveAccessibleDescription(expect.stringContaining("If an AI agent installed Purser"));
    // Both supported deployments: Docker Compose and the Helm chart.
    expect(code).toHaveAccessibleDescription(
      expect.stringContaining("kubectl logs deploy/purser-api | grep setup_code"),
    );
    // In reading and keyboard order the code comes before the account fields.
    const order = [code, screen.getByLabelText("Email"), screen.getByLabelText("Password (8+ characters)")];
    expect(order.map((el) => el.compareDocumentPosition(order[2]) & Node.DOCUMENT_POSITION_FOLLOWING)).toEqual([
      Node.DOCUMENT_POSITION_FOLLOWING,
      Node.DOCUMENT_POSITION_FOLLOWING,
      0,
    ]);
  });

  it("is reached and submitted from the keyboard alone", async () => {
    mockApi({
      "POST /auth/setup": ok({ status: "created" }, 201),
      "GET /auth/encryption-key": ok(KEY),
    });
    const onCreated = vi.fn();
    const { user } = renderWithProviders(<CreateAdminStep onCreated={onCreated} />);

    await user.tab();
    expect(screen.getByLabelText("Setup code")).toHaveFocus();
    await user.keyboard(CODE);
    await user.tab();
    await user.keyboard("admin@example.test");
    await user.tab();
    await user.keyboard("long-enough{Enter}");

    await waitFor(() => expect(onCreated).toHaveBeenCalledWith(KEY));
  });

  it("sends the code without the spaces a paste brings along", async () => {
    mockApi({
      "POST /auth/setup": ok({ status: "created" }, 201),
      "GET /auth/encryption-key": ok(KEY),
    });
    const view = renderWithProviders(<CreateAdminStep onCreated={vi.fn()} />);

    await submit(view, `  ${CODE} `);

    await waitFor(() => expect(apiMock.GET).toHaveBeenCalledWith("/auth/encryption-key"));
    expect(apiMock.POST).toHaveBeenCalledWith("/auth/setup", {
      body: { email: "admin@example.test", password: "long-enough", setup_code: CODE },
    });
  });

  it("does not submit without a setup code", async () => {
    mockApi({});
    const view = renderWithProviders(<CreateAdminStep onCreated={vi.fn()} />);

    await view.user.type(screen.getByLabelText("Email"), "admin@example.test");
    await view.user.type(screen.getByLabelText("Password (8+ characters)"), "long-enough");
    await view.user.click(screen.getByRole("button", { name: "Create admin" }));

    expect(screen.getByLabelText("Setup code")).toBeInvalid();
    expect(apiMock.POST).not.toHaveBeenCalled();
  });

  it("says what to do about a wrong setup code, and lets the person try again", async () => {
    const refusal =
      "That setup code is not right. Use the value of setup_code in the line Purser prints to its log " +
      "when it starts (docker compose logs purser | grep setup_code). The code stays the same until the " +
      "admin account exists.";
    mockApi({ "POST /auth/setup": fail(403, refusal) });
    const onCreated = vi.fn();
    const view = renderWithProviders(<CreateAdminStep onCreated={onCreated} />);

    await submit(view, "WR0N-GC0D-EWR0-NGC0");

    // Announced (role=alert), with the server's own words.
    expect(await screen.findByRole("alert")).toHaveTextContent(refusal);
    // What was typed stays, so a typo can be corrected rather than retyped.
    expect(screen.getByLabelText("Setup code")).toHaveValue("WR0N-GC0D-EWR0-NGC0");
    expect(screen.getByRole("button", { name: "Create admin" })).toBeEnabled();
    expect(onCreated).not.toHaveBeenCalled();
    expect(apiMock.GET).not.toHaveBeenCalledWith("/auth/encryption-key");
  });

  it("says how long to wait after too many wrong codes", async () => {
    mockApi({ "POST /auth/setup": fail(429, "too many wrong setup codes; try again in 30 seconds") });
    const view = renderWithProviders(<CreateAdminStep onCreated={vi.fn()} />);

    await submit(view);

    expect(await screen.findByRole("alert")).toHaveTextContent("try again in 30 seconds");
  });

  it("hands over no key when it was already acknowledged", async () => {
    mockApi({
      "POST /auth/setup": ok({ status: "created" }, 201),
      "GET /auth/encryption-key": fail(410, "encryption key already acknowledged"),
    });
    const onCreated = vi.fn();
    const view = renderWithProviders(<CreateAdminStep onCreated={onCreated} />);

    await submit(view);

    await waitFor(() => expect(onCreated).toHaveBeenCalledWith(null));
    expect(screen.queryByText("encryption key already acknowledged")).not.toBeInTheDocument();
  });

  it("stays put with the server's reason when setup is refused", async () => {
    mockApi({ "POST /auth/setup": fail(409, "setup already completed") });
    const onCreated = vi.fn();
    const view = renderWithProviders(<CreateAdminStep onCreated={onCreated} />);

    await submit(view);

    expect(await screen.findByText("setup already completed")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Create admin" })).toBeEnabled();
    expect(onCreated).not.toHaveBeenCalled();
    expect(apiMock.GET).not.toHaveBeenCalledWith("/auth/encryption-key");
  });
});
