/// <reference types="vite/client" />
/* Theme tokens (#543): the SPA paints only through the tokens in index.css,
 * each token has a dark value, and the text tokens keep WCAG AA contrast
 * (4.5:1) on the surfaces they sit on in both schemes. The appearance switch
 * (#818) applies the dark values under an explicit `data-theme="dark"` and,
 * for System, under prefers-color-scheme unless the choice is light. */

import { describe, expect, it } from "vitest";
import css from "./index.css?raw";

type Oklch = [number, number, number];

/** `--color-x: oklch(L C H);` declarations inside the first `{...}` after `start`. */
function tokens(source: string, start: string): Record<string, Oklch> {
  const from = source.indexOf(start);
  expect(from, `${start} block`).toBeGreaterThanOrEqual(0);
  const body = source.slice(from, source.indexOf("}", from));
  const out: Record<string, Oklch> = {};
  for (const m of body.matchAll(/--color-([\w-]+):\s*oklch\(([\d.]+) ([\d.]+) ([\d.]+)\)/g)) {
    out[m[1]] = [Number(m[2]), Number(m[3]), Number(m[4])];
  }
  return out;
}

const light = tokens(css, "@theme {");
/** The dark scheme a person picked explicitly (Dark). */
const dark = tokens(css, ':root[data-theme="dark"] {');
/** The dark scheme System follows when the OS is dark. */
const systemDark = tokens(css, ':root:not([data-theme="light"]) {');

/** Relative luminance (WCAG) of an oklch color, via linear sRGB. */
function luminance([L, C, h]: Oklch): number {
  const a = C * Math.cos((h * Math.PI) / 180);
  const b = C * Math.sin((h * Math.PI) / 180);
  const l = (L + 0.3963377774 * a + 0.2158037573 * b) ** 3;
  const m = (L - 0.1055613458 * a - 0.0638541728 * b) ** 3;
  const s = (L - 0.0894841775 * a - 1.291485548 * b) ** 3;
  const clamp = (x: number) => Math.min(1, Math.max(0, x));
  const r = clamp(4.0767416621 * l - 3.3077115913 * m + 0.2309699292 * s);
  const g = clamp(-1.2684380046 * l + 2.6097574011 * m - 0.3413193965 * s);
  const bl = clamp(-0.0041960863 * l - 0.7034186147 * m + 1.707614701 * s);
  return 0.2126 * r + 0.7152 * g + 0.0722 * bl;
}

function contrast(fg: Oklch, bg: Oklch): number {
  const [hi, lo] = [luminance(fg), luminance(bg)].sort((x, y) => y - x);
  return (hi + 0.05) / (lo + 0.05);
}

// Text token -> the surfaces it is drawn on.
const SURFACES = ["background", "card", "muted"];
const TEXT_PAIRS: [string, string][] = [
  ...["foreground", "muted-foreground", "primary", "destructive", "success", "warning"].flatMap(
    (fg) => SURFACES.map((bg): [string, string] => [fg, bg]),
  ),
  ["primary-foreground", "primary"],
  ["destructive-foreground", "destructive"],
  ["agent", "agent-soft"],
  ["agent-foreground", "agent"],
  ["agent-glyph", "agent-tile"],
  // Badges: <Badge variant="green|amber|red">.
  ["success", "success-soft"],
  // The line that takes a match's difference (SplitCard.tsx).
  ["foreground", "warning-soft"],
  ["muted-foreground", "warning-soft"],
  ["success", "warning-soft"],
  ["warning", "warning-soft"],
  ["destructive", "destructive-soft"],
];

describe("theme tokens", () => {
  it("gives every light token a dark value, and no extras", () => {
    const colors = Object.keys(light).sort();
    expect(colors.length).toBeGreaterThan(10);
    expect(Object.keys(dark).sort()).toEqual(colors);
  });

  it("gives each asset class a colour in light and in dark (#1345)", () => {
    const vars = (start: string) => {
      const from = css.indexOf(start);
      return [...css.slice(from, css.indexOf("}", from)).matchAll(/--asset-([\w-]+):\s*oklch\(([^)]+)\)/g)]
        .map((m) => [m[1], m[2]]);
    };
    const keys = ["us-stocks", "international-stocks", "bonds", "cash", "real-estate", "commodities", "crypto", "other", "unclassified"];
    const lightAsset = vars(":root {");
    const darkAsset = vars(':root[data-theme="dark"] {');
    expect(lightAsset.map(([k]) => k)).toEqual(keys);
    expect(darkAsset.map(([k]) => k)).toEqual(keys);
    // Each is redrawn for the dark surface, not left at its light value.
    lightAsset.forEach(([k, v], i) => expect(darkAsset[i][1], k).not.toBe(v));
  });

  it("lets native controls follow the scheme", () => {
    expect(css).toMatch(/color-scheme:\s*light dark/);
  });

  it("applies the dark values when Dark is chosen, with dark native controls", () => {
    const block = css.slice(css.indexOf(':root[data-theme="dark"] {'));
    expect(block.slice(0, block.indexOf("}"))).toMatch(/color-scheme:\s*dark;/);
    expect(Object.keys(dark).length).toBeGreaterThan(10);
  });

  it("keeps Light light even on a dark OS, with light native controls", () => {
    const block = css.slice(css.indexOf(':root[data-theme="light"] {'));
    expect(block.slice(0, block.indexOf("}"))).toMatch(/color-scheme:\s*light;/);
    // System's dark block is keyed off "not light", inside the OS media query.
    const media = css.indexOf("@media (prefers-color-scheme: dark)");
    expect(media).toBeGreaterThanOrEqual(0);
    expect(css.indexOf(':root:not([data-theme="light"]) {', media)).toBeGreaterThan(media);
  });

  it("gives System on a dark OS exactly the Dark values", () => {
    expect(systemDark).toEqual(dark);
    // Every custom property, not only the colors (the chart lines too).
    const props = (start: string) => {
      const from = css.indexOf(start);
      return [...css.slice(from, css.indexOf("}", from)).matchAll(/(--[\w-]+):\s*([^;]+);/g)].map((m) => `${m[1]}: ${m[2]}`);
    };
    expect(props(':root:not([data-theme="light"]) {')).toEqual(props(':root[data-theme="dark"] {'));
  });

  it.each([
    ["light", light],
    ["dark", dark],
  ])("keeps text at WCAG AA contrast in the %s scheme", (_, theme) => {
    const failing = TEXT_PAIRS.map(([fg, bg]) => ({ pair: `${fg} on ${bg}`, ratio: contrast(theme[fg], theme[bg]) }))
      .filter(({ ratio }) => ratio < 4.5)
      .map(({ pair, ratio }) => `${pair}: ${ratio.toFixed(2)}`);
    expect(failing).toEqual([]);
  });
});

describe("components", () => {
  // Every non-test source file, as text.
  const sources = import.meta.glob(["./**/*.{ts,tsx}", "!./**/*.test.{ts,tsx}", "!./test/**", "!./api/**"], {
    query: "?raw",
    import: "default",
    eager: true,
  }) as Record<string, string>;

  it("color only through theme tokens", () => {
    // A literal palette utility (text-red-700, bg-emerald-50, ...), a `dark:`
    // variant or a hex color would skip the dark scheme or fork it.
    const literal =
      /\b(?:[a-z]+:)?(?:text|bg|border|ring|fill|stroke|outline|divide|decoration|from|to|via|accent|caret|shadow)-(?:red|orange|amber|yellow|lime|green|emerald|teal|cyan|sky|blue|indigo|violet|purple|fuchsia|pink|rose|slate|gray|zinc|neutral|stone|white|black)\b|\bdark:|["'`]#[0-9a-fA-F]{3,8}["'`]/;
    const offenders = Object.entries(sources).flatMap(([file, text]) =>
      text
        .split("\n")
        .map((line, i) => [line, i + 1] as const)
        .filter(([line]) => literal.test(line))
        .map(([line, n]) => `${file}:${n}: ${line.trim()}`),
    );
    expect(Object.keys(sources).length).toBeGreaterThan(20);
    expect(offenders).toEqual([]);
  });

  it("sets no money in monospace (#818): tabular figures line amounts up", () => {
    // font-mono stays for code (tokens, ids, paths, symbols, cron text); a
    // line that formats money must not carry it.
    const offenders = Object.entries(sources).flatMap(([file, text]) =>
      text
        .split("\n")
        .map((line, i) => [line, i + 1] as const)
        .filter(([line]) => /font-mono/.test(line) && /formatMoney|\bmoney\(|amount|balance/i.test(line))
        .map(([line, n]) => `${file}:${n}: ${line.trim()}`),
    );
    expect(offenders).toEqual([]);
  });
});
