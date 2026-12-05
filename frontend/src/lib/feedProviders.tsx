import { Badge } from "../components/ui";
import type { components } from "../api/schema";

type ConfigOut = components["schemas"]["ConfigOut"];

/** A bank-data provider as the Connections page and the first-run wizard
 * list it (decision 218). */
export interface FeedProvider {
  /** The `provider` a connection carries (GET /connections). */
  id: "simplefin" | "plaid";
  name: string;
  /** What it is and what it costs the person, in plain words. */
  description: string;
  /** What it will be, shown instead while this instance does not offer it. */
  soon?: string;
  /** Whether this instance offers it. `config` is GET /config (admin only):
   * a provider the server switches off reads "Coming soon" until it says on. */
  available: (config: ConfigOut | undefined) => boolean;
}

export type FeedProviderId = FeedProvider["id"];

/** The one list of providers, in the order the pages show them. A further
 * provider is one more entry here and its component on each page (`MANAGE`
 * in Settings -> Connections, `SETUP` in the wizard's bank step); both are
 * keyed by `id`, so a missing component is a compile error. */
export const FEED_PROVIDERS: readonly FeedProvider[] = [
  {
    id: "simplefin",
    name: "SimpleFIN",
    description:
      "Brings in your banks' and cards' transactions through SimpleFIN Bridge, a subscription you pay SimpleFIN for, not Purser.",
    available: () => true,
  },
  {
    id: "plaid",
    name: "Plaid",
    description: "Links a brokerage through your own Plaid account and keys, billed by Plaid, not Purser.",
    soon: "Will link banks, cards and brokerages through your own Plaid account, billed by Plaid.",
    // Plaid is paused (#688): built, but switched off unless the server has it on.
    available: (config) => config?.plaid_enabled === true,
  },
];

/** A connection's provider by name, or the id the server sent. */
export function providerName(id: string): string {
  return FEED_PROVIDERS.find((p) => p.id === id)?.name ?? id;
}

/** A provider this instance does not offer yet: greyed out, nothing to click
 * or focus, read as "<name>, coming soon". */
export function ComingSoonProvider({ provider, level = 2 }: { provider: FeedProvider; level?: 2 | 3 }) {
  const Heading = level === 3 ? "h3" : "h2";
  return (
    <section
      aria-label={`${provider.name}, coming soon`}
      className="min-w-0 rounded-xl border border-dashed border-border p-4 text-muted-foreground sm:p-6"
    >
      <div className="flex flex-wrap items-center gap-2">
        <Heading className="text-base font-semibold">{provider.name}</Heading>
        <Badge>Coming soon</Badge>
      </div>
      <p className="mt-1 text-sm">{provider.soon ?? provider.description}</p>
    </section>
  );
}
