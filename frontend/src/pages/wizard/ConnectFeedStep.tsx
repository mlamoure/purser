import { useState, type ComponentType } from "react";
import { useQuery } from "@tanstack/react-query";
import { Button, Card, CardTitle, ErrorText, Input, Label } from "../../components/ui";
import { configQuery } from "../../lib/config";
import { ComingSoonProvider, FEED_PROVIDERS, type FeedProviderId } from "../../lib/feedProviders";
import { useStepRunner } from "./useStepRunner";

/** What a provider's part of the step gets. */
type SetupProps = {
  connect: (setupToken: string) => Promise<void>;
  onConnected: () => void;
};

/** SimpleFIN: exchange a setup token (`connect`, from useFeedConnection). */
function SimpleFinSetup({ connect, onConnected }: SetupProps) {
  const { busy, error, run } = useStepRunner();
  const [setupToken, setSetupToken] = useState("");
  return (
    <>
      <p className="mb-4 text-sm text-muted-foreground">
        Get a <b>setup token</b> from{" "}
        <a className="underline" href="https://bridge.simplefin.org" target="_blank" rel="noreferrer">
          SimpleFIN Bridge
        </a>{" "}
        (Bridge → Connections → “Get setup token”) and paste it below. The token is
        exchanged once; the resulting access URL is stored encrypted.
      </p>
      <form
        className="space-y-4"
        onSubmit={(e) => {
          e.preventDefault();
          run(async () => {
            await connect(setupToken.trim());
            onConnected();
          });
        }}
      >
        <div className="space-y-1">
          <Label htmlFor="setup-feed-token">Setup token</Label>
          <Input id="setup-feed-token" value={setupToken} onChange={(e) => setSetupToken(e.target.value)} placeholder="aHR0cHM6Ly9…" required />
        </div>
        <Button type="submit" disabled={busy}>{busy ? "Connecting…" : "Connect & fetch"}</Button>
        <ErrorText>{error}</ErrorText>
      </form>
    </>
  );
}

/** Plaid, on an instance that switched it on: linked after setup, where its
 * keys are entered. */
function PlaidSetup() {
  return (
    <p className="text-sm text-muted-foreground">
      Add your Plaid keys and link an institution in <b>Settings → Connections</b> once setup is done.
    </p>
  );
}

/** Each provider's part of this step, keyed like FEED_PROVIDERS. */
const SETUP: Record<FeedProviderId, ComponentType<SetupProps>> = {
  simplefin: SimpleFinSetup,
  plaid: PlaidSetup,
};

/** Step 3: the bank-data providers (decision 218), SimpleFIN's setup token
 * first; a provider the server has switched off reads "Coming soon". "Skip
 * for now" skips the whole step, so it sits below the providers. The admin
 * created in step 1 is signed in, so GET /config says which are on. */
export function ConnectFeedStep({ onSkip, ...props }: SetupProps & { onSkip: () => void }) {
  const config = useQuery(configQuery);
  return (
    <Card>
      <CardTitle>Connect your bank feed</CardTitle>
      <div className="space-y-6">
        {FEED_PROVIDERS.map((p) => {
          if (!p.available(config.data)) return <ComingSoonProvider key={p.id} provider={p} level={3} />;
          const Setup = SETUP[p.id];
          return (
            <section key={p.id} aria-labelledby={`setup-provider-${p.id}`}>
              <h3 id={`setup-provider-${p.id}`} className="text-base font-semibold">
                {p.name}
              </h3>
              <p className="mb-3 text-sm text-muted-foreground">{p.description}</p>
              <Setup {...props} />
            </section>
          );
        })}
      </div>
      <div className="mt-6 border-t border-border pt-4">
        <Button type="button" variant="ghost" onClick={() => onSkip()}>
          Skip for now
        </Button>
      </div>
    </Card>
  );
}
