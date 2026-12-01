import { act, renderHook } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { THEME_STORAGE_KEY, applyAppearance, readAppearance, useAppearance } from "./theme";

afterEach(() => {
  window.localStorage.clear();
  delete document.documentElement.dataset.theme;
  vi.restoreAllMocks();
});

describe("appearance (#818)", () => {
  it("defaults to System, and ignores a value it does not know", () => {
    expect(readAppearance()).toBe("system");
    window.localStorage.setItem(THEME_STORAGE_KEY, "sepia");
    expect(readAppearance()).toBe("system");
  });

  it("applies a choice to <html> and stores it", () => {
    applyAppearance("dark");
    expect(document.documentElement.dataset.theme).toBe("dark");
    expect(readAppearance()).toBe("dark");
    applyAppearance("system");
    expect(document.documentElement.dataset.theme).toBe("system");
    expect(window.localStorage.getItem(THEME_STORAGE_KEY)).toBe("system");
  });

  it("still paints the choice when storage is blocked", () => {
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new Error("blocked");
    });
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new Error("blocked");
    });
    applyAppearance("light");
    expect(document.documentElement.dataset.theme).toBe("light");
    expect(readAppearance()).toBe("system");
  });

  it("starts the hook from the stored choice and updates it", () => {
    window.localStorage.setItem(THEME_STORAGE_KEY, "light");
    const { result } = renderHook(() => useAppearance());
    expect(result.current[0]).toBe("light");
    act(() => result.current[1]("dark"));
    expect(result.current[0]).toBe("dark");
    expect(document.documentElement.dataset.theme).toBe("dark");
  });

  it("matches the pre-paint script in index.html (same key, same values)", async () => {
    const html = (await import("../../index.html?raw")).default;
    expect(html).toContain(`localStorage.getItem("${THEME_STORAGE_KEY}")`);
    expect(html).toMatch(/t === "light" \|\| t === "dark" \? t : "system"/);
  });
});
