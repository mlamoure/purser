import { describe, expect, it } from "vitest";
import { latest, relativeTime } from "./relativeTime";

const NOW = Date.parse("2026-11-17T12:00:00Z");
const ago = (seconds: number) => new Date(NOW - seconds * 1000).toISOString();

describe("relativeTime", () => {
  it.each([
    [10, "just now"],
    [60, "1 minute ago"],
    [14 * 60, "14 minutes ago"],
    [2 * 3600, "2 hours ago"],
    [26 * 3600, "yesterday"],
    [3 * 86400, "3 days ago"],
    [15 * 86400, "2 weeks ago"],
    [65 * 86400, "2 months ago"],
    [400 * 86400, "last year"],
  ])("%i seconds ago reads %s", (seconds, words) => {
    expect(relativeTime(ago(seconds), NOW)).toBe(words);
  });

  it("reads a time slightly ahead as just now, and nothing as null", () => {
    expect(relativeTime(ago(-30), NOW)).toBe("just now");
    expect(relativeTime(null, NOW)).toBeNull();
    expect(relativeTime("", NOW)).toBeNull();
    expect(relativeTime("not a time", NOW)).toBeNull();
  });
});

describe("latest", () => {
  it("picks the newest instant and skips the missing ones", () => {
    expect(latest([ago(3600), null, ago(60), undefined, ago(7200)])).toBe(ago(60));
    expect(latest([null, undefined])).toBeNull();
  });
});
