import { useState } from "react";
import { Badge } from "../components/ui";
import { ConnectAgentStep } from "./wizard/ConnectAgentStep";
import { ConnectFeedStep } from "./wizard/ConnectFeedStep";
import { CreateAdminStep } from "./wizard/CreateAdminStep";
import { EncryptionKeyStep, type EncryptionKey } from "./wizard/EncryptionKeyStep";
import { ImportHistoryStep } from "./wizard/ImportHistoryStep";
import { MapAccountsStep } from "./wizard/MapAccountsStep";
import { useFeedConnection } from "./wizard/useFeedConnection";

const STEPS = [
  "Create admin",
  "Record encryption key",
  "Connect bank feed",
  "Map accounts",
  "Import history",
  "Connect agent",
];

// Leaving the wizard is a full page load, so the app re-reads setup status.
const leaveWizard = () => {
  window.location.href = "/";
};

// First-run wizard: create admin -> record encryption key -> connect a bank feed
// -> map accounts -> optional QIF import -> connect agent. Reaching first sync
// and a connected agent should need no docs.
//
// Each step is a component under ./wizard/ with its own form and busy/error
// state. This shell holds only what crosses steps: the step index (0-based;
// the badges count from 1), the encryption key between creating the admin
// and recording it, and the SimpleFIN connection between connecting the feed
// and mapping its accounts (useFeedConnection).
export default function Wizard() {
  const [step, setStep] = useState(0);
  const [keyInfo, setKeyInfo] = useState<EncryptionKey | null>(null);
  const feed = useFeedConnection();

  return (
    <div className="mx-auto max-w-2xl p-10">
      <h1 className="mb-2 text-2xl font-semibold tracking-tight">Welcome to Purser</h1>
      <p className="mb-6 text-sm text-muted-foreground">
        Set up your server in six steps. You can connect your bank and AI agent now or later.
      </p>
      <div className="mb-6 flex flex-wrap gap-2">
        {STEPS.map((s, i) => (
          <Badge key={s} variant={i === step ? "green" : "default"}>
            {i + 1}. {s}
          </Badge>
        ))}
      </div>

      {step === 0 && (
        <CreateAdminStep
          onCreated={(key) => {
            if (key) {
              setKeyInfo(key);
              setStep(1);
            } else {
              setStep(2);
            }
          }}
        />
      )}

      {step === 1 && keyInfo && (
        <EncryptionKeyStep
          keyInfo={keyInfo}
          onAcknowledged={() => {
            setKeyInfo(null); // never keep the key in memory past this step
            setStep(2);
          }}
        />
      )}

      {step === 2 && (
        <ConnectFeedStep
          connect={feed.connect}
          onConnected={() => setStep(3)}
          onSkip={() => setStep(4)}
        />
      )}

      {step === 3 && feed.connectionId && (
        <MapAccountsStep
          discovered={feed.discovered}
          mapAccount={feed.mapAccount}
          onContinue={() => setStep(4)}
        />
      )}

      {step === 4 && <ImportHistoryStep onDone={() => setStep(5)} />}

      {step === 5 && (
        <>
          <aside aria-labelledby="desktop-app" className="mb-4 rounded-lg border bg-muted/50 p-4 text-sm">
            <h2 id="desktop-app" className="font-semibold">Using Linux or a Mac?</h2>
            <p className="mt-1">
              We recommend{" "}
              <a
                href="https://mlamoure.github.io/purser/how-to/clients/#install-purser-for-linux"
                target="_blank"
                rel="noopener noreferrer"
                className="font-medium underline underline-offset-4"
              >
                Purser for Linux
              </a>{" "}
              or{" "}
              <a
                href="https://mlamoure.github.io/purser/how-to/clients/#install-purser-for-mac"
                target="_blank"
                rel="noopener noreferrer"
                className="font-medium underline underline-offset-4"
              >
                Purser for Mac
              </a>{" "}
              for quick access from your desktop. After setup, open Settings → Agents &amp; API
              → Signed-in devices → Connect a device. You can also keep using Purser in this browser.
            </p>
          </aside>
          <ConnectAgentStep onExit={leaveWizard} />
        </>
      )}
    </div>
  );
}
