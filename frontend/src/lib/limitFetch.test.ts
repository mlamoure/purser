import { describe, expect, it } from "vitest";
import { limitConcurrency } from "./limitFetch";

/** A fetch whose calls stay open until the test settles them. */
function heldFetch() {
  const open: { url: string; settle: (fail?: boolean) => void }[] = [];
  let peak = 0;
  let inFlight = 0;
  const fetchFn = ((input: RequestInfo | URL) =>
    new Promise<Response>((resolve, reject) => {
      inFlight += 1;
      peak = Math.max(peak, inFlight);
      open.push({
        url: String(input),
        settle: (fail) => {
          inFlight -= 1;
          if (fail) reject(new Error("network"));
          else resolve(new Response("ok"));
        },
      });
    })) as typeof fetch;
  return { fetchFn, open, peak: () => peak };
}

const tick = () => new Promise((resolve) => setTimeout(resolve, 0));

describe("limitConcurrency (#941)", () => {
  it("never has more than the limit in flight, and runs the rest in order", async () => {
    const held = heldFetch();
    const limited = limitConcurrency(held.fetchFn, 2);
    const done: string[] = [];
    const calls = ["a", "b", "c", "d", "e"].map((name) =>
      limited(`/${name}`).then(() => done.push(name)),
    );
    await tick();
    expect(held.open.map((o) => o.url)).toEqual(["/a", "/b"]);

    held.open[0].settle();
    await tick();
    expect(held.open.map((o) => o.url)).toEqual(["/a", "/b", "/c"]);

    for (let i = 1; i < 5; i += 1) {
      held.open[i].settle();
      await tick();
    }
    await Promise.all(calls);
    expect(done).toEqual(["a", "b", "c", "d", "e"]);
    expect(held.peak()).toBe(2);
  });

  it("gives the slot back when a request fails", async () => {
    const held = heldFetch();
    const limited = limitConcurrency(held.fetchFn, 1);
    const first = limited("/a");
    const second = limited("/b");
    await tick();
    expect(held.open).toHaveLength(1);
    held.open[0].settle(true);
    await expect(first).rejects.toThrow("network");
    await tick();
    expect(held.open.map((o) => o.url)).toEqual(["/a", "/b"]);
    held.open[1].settle();
    await expect(second).resolves.toBeInstanceOf(Response);
  });
});
