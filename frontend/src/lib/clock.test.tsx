import { screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { fail, mockApi, ok } from "../test/api";
import { renderWithProviders } from "../test/render";
import { localToday, useFormatTimestamp, useLedgerToday, useSettledToday } from "./clock";

function Stamp({ iso }: { iso: string }) {
  const formatTimestamp = useFormatTimestamp();
  return (
    <p>
      {useLedgerToday()} · {formatTimestamp(iso)}
    </p>
  );
}

describe("useFormatTimestamp (#540)", () => {
  it("formats in the household time zone GET /clock reports", async () => {
    mockApi({
      "GET /clock": ok({ ledger_today: "2026-11-17", timezone: "America/Chicago" }),
    });
    renderWithProviders(<Stamp iso="2026-11-17T14:42:00Z" />);
    expect(await screen.findByText("2026-11-17 · Nov 17, 2026, 8:42 AM")).toBeInTheDocument();
  });
});

function Settled() {
  const today = useSettledToday();
  return <p>{today === null ? "waiting" : `day ${today}`}</p>;
}

describe("useSettledToday (#826, #828)", () => {
  it("is null until GET /clock answers, then the ledger day", async () => {
    let answer: (value: { data: unknown }) => void = () => {};
    mockApi({ "GET /clock": () => new Promise((resolve) => (answer = resolve)) });
    renderWithProviders(<Settled />);
    expect(screen.getByText("waiting")).toBeInTheDocument();
    answer({ data: { ledger_today: "2026-11-17", timezone: "UTC" } });
    expect(await screen.findByText("day 2026-11-17")).toBeInTheDocument();
  });

  it("falls back to the browser's day when GET /clock fails", async () => {
    mockApi({ "GET /clock": fail(500, "down") });
    renderWithProviders(<Settled />);
    expect(await screen.findByText(`day ${localToday()}`)).toBeInTheDocument();
  });
});
