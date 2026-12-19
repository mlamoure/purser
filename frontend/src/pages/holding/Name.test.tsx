import { screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { mockApi, ok } from "../../test/api";
import { renderWithProviders } from "../../test/render";
import { NamedBy } from "./Name";

describe("NamedBy (#1343)", () => {
  it("dates a capture by the ledger's day, not the UTC one", async () => {
    mockApi({ "GET /clock": ok({ ledger_today: "2024-02-21", timezone: "America/Los_Angeles" }) });
    renderWithProviders(<NamedBy source="capture" on="2024-02-21T03:00:00Z" />);
    expect(await screen.findByText("named by the capture of Feb 20, 2024")).toBeInTheDocument();
  });

  it("names a day as it is, the person, and a name no capture gave", () => {
    mockApi({ "GET /clock": ok({ ledger_today: "2024-02-21", timezone: "UTC" }) });
    renderWithProviders(
      <>
        <NamedBy source="capture" on="2024-02-01" />
        <NamedBy source="person" on="2024-02-01" />
        <NamedBy source="capture" on={null} />
        <NamedBy source={null} />
      </>,
    );
    expect(screen.getByText("named by the capture of Feb 1, 2024")).toBeInTheDocument();
    expect(screen.getByText("named by you")).toBeInTheDocument();
    expect(screen.getByText("named when it was recorded")).toBeInTheDocument();
  });
});
