/* Component/unit tests for the SPA (issue #209): vitest + Testing Library in
 * jsdom, headless (`npm test` = `vitest run`). Extends vite.config.ts so tests
 * compile through the same plugins as the build. Test files sit next to the
 * code they cover (`Foo.test.tsx` beside `Foo.tsx`) and are type-checked by
 * `tsc -b` along with it; the helpers they share live in src/test/. MCP
 * widget views are covered too (`widgets/<name>/view.test.ts`, #347), and
 * type-checked by `tsc -p tsconfig.widgets.json` with the widget tree. */

import { defineConfig, mergeConfig } from "vitest/config";
import viteConfig from "./vite.config.ts";

export default mergeConfig(
  viteConfig,
  defineConfig({
    test: {
      environment: "jsdom",
      include: ["src/**/*.test.{ts,tsx}", "widgets/**/*.test.ts"],
      setupFiles: ["./src/test/setup.ts"],
      // 15 s per test, not vitest's 5 s (#1386): under CPU load a test with
      // several waits can pass 5 s; idle, every test finishes in a few.
      testTimeout: 15_000,
      // Vitest stubs CSS to "" unless a file is listed here; the theme tests
      // (#543, #556) read the token sources as text (`index.css?raw`,
      // `widgets/lib/theme.css?raw`).
      css: { include: [/src\/index\.css/, /widgets\/lib\/theme\.css/] },
    },
  }),
);
