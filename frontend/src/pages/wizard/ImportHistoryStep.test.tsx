import { screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { mockApi, ok } from "../../test/api";
import { renderWithProviders } from "../../test/render";
import { ImportHistoryStep } from "./ImportHistoryStep";

describe("ImportHistoryStep", () => {
  it("mounts the Import page's flow and can be skipped", async () => {
    mockApi({ "GET /accounts": ok([]), "GET /categories": ok([]) });
    const onDone = vi.fn();
    const { user } = renderWithProviders(<ImportHistoryStep onDone={onDone} />);

    expect(screen.getByRole("heading", { name: "Import history (optional)" })).toBeInTheDocument();
    expect(screen.getByLabelText("File to import")).toBeInTheDocument();
    expect(screen.getByRole("list", { name: "Import steps" })).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Skip for now" }));

    expect(onDone).toHaveBeenCalledOnce();
  });
});
