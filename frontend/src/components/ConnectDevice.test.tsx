import { screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { encode } from "uqr";
import { fail, mockApi, ok } from "../test/api";
import { CONNECT_FINGERPRINT, connectLinkOut } from "../test/fixtures";
import { renderWithProviders } from "../test/render";
import ConnectDevice from "./ConnectDevice";

describe("ConnectDevice", () => {
  it("shows the link, its QR code and the fingerprint the app will pin", async () => {
    mockApi({ "GET /connect": ok(connectLinkOut()) });
    renderWithProviders(<ConnectDevice />);
    expect(screen.getByRole("heading", { name: "Connect a device" })).toBeInTheDocument();
    const link = connectLinkOut().link;
    expect(await screen.findByText(link)).toBeInTheDocument();
    const qr = screen.getByRole("img", { name: "QR code of the connection link" });
    // The code is the whole link (not only the address), drawn module by module.
    const { size, data } = encode(link, { ecc: "M", border: 2 });
    expect(qr).toHaveAttribute("viewBox", `0 0 ${size} ${size}`);
    const dark = data.flat().filter(Boolean).length;
    expect(qr.querySelector("path")?.getAttribute("d")?.match(/M/g)).toHaveLength(dark);
    expect(screen.getByText(CONNECT_FINGERPRINT)).toBeInTheDocument();
    expect(screen.getByText(/A\s+browser opened at that address warns/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Copy link" })).toBeInTheDocument();
    // Never into a trust store (#1350 review); checked out of band on the host.
    expect(screen.getByText(/Never add Purser's\s+certificate/)).toBeInTheDocument();
    expect(screen.getByText("purser admin connect-link")).toBeInTheDocument();
  });

  it("says the app checks the certificate the ordinary way behind HTTPS", async () => {
    const link = "purser://connect?url=https://purser.example.com&trust=system";
    mockApi({
      "GET /connect": ok(
        connectLinkOut({ link, url: "https://purser.example.com", trust: "system", fingerprint: null }),
      ),
    });
    renderWithProviders(<ConnectDevice />);
    expect(await screen.findByText(link)).toBeInTheDocument();
    expect(screen.getByText(/checks its\s+certificate the ordinary way/)).toBeInTheDocument();
    expect(screen.queryByText(/fingerprint/)).not.toBeInTheDocument();
  });

  it("says why when the link cannot be read", async () => {
    // A failed HTTPS port is shown with its reason, never hidden (#1350 review).
    const reason =
      "Purser is not serving HTTPS for the Purser apps: [Errno 98] Address already in use.";
    mockApi({ "GET /connect": fail(503, reason) });
    renderWithProviders(<ConnectDevice />);
    expect(
      await screen.findByText(`Could not load the connection link: ${reason}`),
    ).toBeInTheDocument();
    expect(screen.queryByRole("img")).not.toBeInTheDocument();
  });
});
