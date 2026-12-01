import { useState } from "react";
import { Button, Card, CardTitle, ErrorText, Input, Label } from "../../components/ui";
import { api, errorDetail } from "../../lib/api";
import type { EncryptionKey } from "./EncryptionKeyStep";
import { useStepRunner } from "./useStepRunner";

/** The command that prints the setup code on the supported Docker Compose
 * install; the setup guide and the server's refusal name the same one. */
export const SETUP_CODE_COMMAND = "docker compose logs purser | grep setup_code";
/** The same on Kubernetes with the Helm chart (release `purser`). */
export const SETUP_CODE_COMMAND_HELM = "kubectl logs deploy/purser-api | grep setup_code";

/** Step 1: create the admin account, then fetch the encryption key for step 2.
 * `onCreated(null)` means the key was already acknowledged (410 on a
 * re-entered wizard), so the key step is skipped.
 *
 * Creating the first admin needs the setup code Purser prints to its log
 * (#657): this page is open to anyone who can reach the address until the
 * admin exists, and only someone with access to the server can read the log. */
export function CreateAdminStep({ onCreated }: { onCreated: (key: EncryptionKey | null) => void }) {
  const { busy, error, run } = useStepRunner();
  const [setupCode, setSetupCode] = useState("");
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");

  return (
    <Card>
      <CardTitle>Create the admin account</CardTitle>
      <form
        className="space-y-4"
        onSubmit={(e) => {
          e.preventDefault();
          run(async () => {
            const { error: err } = await api.POST("/auth/setup", {
              body: { email, password, setup_code: setupCode.trim() },
            });
            if (err) throw new Error(errorDetail(err));
            // Reveal the key for recording; already-acknowledged (410,
            // re-entered wizard) skips straight to the feed step.
            const { data: keyData } = await api.GET("/auth/encryption-key");
            onCreated(keyData ?? null);
          });
        }}
      >
        <div className="space-y-1">
          <Label htmlFor="setup-code">Setup code</Label>
          <Input
            id="setup-code"
            type="text"
            className="font-mono"
            autoComplete="off"
            autoCapitalize="characters"
            autoCorrect="off"
            spellCheck={false}
            aria-describedby="setup-code-help"
            value={setupCode}
            onChange={(e) => setSetupCode(e.target.value)}
            required
          />
          <div id="setup-code-help" className="space-y-1 text-sm text-muted-foreground">
            <p>
              Purser printed this code in its log when it started, so that only someone with access
              to the server can set it up. If an AI agent installed Purser for you, it gave you the
              code with this address. To see it yourself, run this in the folder that holds{" "}
              <code>docker-compose.yml</code>:
            </p>
            <p>
              <code className="break-all rounded bg-muted px-1 py-0.5 font-mono text-foreground">
                {SETUP_CODE_COMMAND}
              </code>
            </p>
            <p>
              The code is the 16 letters and digits after <code>setup_code</code>. Capitals and
              hyphens do not matter. With the Helm chart, the same line is in the API pod's log:{" "}
              <code>{SETUP_CODE_COMMAND_HELM}</code>, with your release's name for{" "}
              <code>purser</code>.
            </p>
          </div>
        </div>
        <div className="space-y-1">
          <Label htmlFor="setup-email">Email</Label>
          <Input id="setup-email" type="email" value={email} onChange={(e) => setEmail(e.target.value)} required />
        </div>
        <div className="space-y-1">
          <Label htmlFor="setup-password">Password (8+ characters)</Label>
          <Input id="setup-password" type="password" minLength={8} value={password} onChange={(e) => setPassword(e.target.value)} required />
        </div>
        <Button type="submit" disabled={busy}>Create admin</Button>
        <ErrorText>{error}</ErrorText>
      </form>
    </Card>
  );
}
