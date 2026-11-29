/* Needs attention widget (issue #720): boots the host bridge with the demo
 * fixture; the cards are drawn by ./view.ts. Synthetic data only. */

import type { NeedsAttentionResult } from "../lib/contracts";
import { initWidget } from "../lib/host";
import "../lib/theme.css";
import { DEMO } from "./demo";
import { render } from "./view";

initWidget<NeedsAttentionResult>({
  name: "attention",
  demo: DEMO,
  displayModes: ["inline", "fullscreen"],
  render,
});
