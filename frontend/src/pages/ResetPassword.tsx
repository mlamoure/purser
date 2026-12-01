import { useId, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import { api, errorDetail } from "../lib/api";
import { Button, Card, CardTitle, ErrorText, Input, Label } from "../components/ui";

/** The rule a new password meets, the same as when a user is created. */
export const PASSWORD_MIN_LENGTH = 8;

/** "Forgot your password?" (#785): say how to get a reset code, then take the
 * email, the code and a new password. The person types the password here, on
 * Purser's own page; whoever handed over the code never learns it. */
export default function ResetPassword({ onReset }: { onReset: () => void }) {
  const [email, setEmail] = useState("");
  const [code, setCode] = useState("");
  const [password, setPassword] = useState("");
  const [again, setAgain] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const id = useId();
  const methods = useQuery({
    queryKey: ["auth-methods"],
    queryFn: async () => {
      const { data, error } = await api.GET("/auth/methods");
      if (error) throw error;
      return data;
    },
  });
  // Why "Set new password" is disabled, so it never disables silently.
  const hint = !email.trim()
    ? "Enter your email."
    : !code.trim()
      ? "Enter the reset code."
      : password.length < PASSWORD_MIN_LENGTH
        ? `The new password needs at least ${PASSWORD_MIN_LENGTH} characters.`
        : password !== again
          ? "The two passwords are not the same."
          : null;

  return (
    <div className="flex min-h-screen items-center justify-center p-4">
      <Card className="w-full max-w-md">
        <CardTitle className="text-2xl tracking-tight">Forgot your password?</CardTitle>
        <div className="mb-4 space-y-2 text-sm text-muted-foreground">
          <p>You need a one-time reset code. Get one from either:</p>
          <ul className="list-disc space-y-1 pl-5">
            <li>an administrator of this Purser (Settings, Users, Reset password), or</li>
            <li>
              the computer Purser runs on:{" "}
              <code className="break-all text-xs">
                docker compose exec purser purser reset-password you@example.com
              </code>
            </li>
          </ul>
          <p>
            Your data is safe either way.{" "}
            {methods.data?.forgot_password_url && (
              <a
                href={methods.data.forgot_password_url}
                className="font-medium text-primary hover:underline"
                target="_blank"
                rel="noreferrer"
              >
                Step-by-step help
              </a>
            )}
          </p>
        </div>
        <form
          className="space-y-4"
          onSubmit={async (e) => {
            e.preventDefault();
            if (hint) return;
            setBusy(true);
            setError(null);
            const { error: err } = await api.POST("/auth/password/reset", {
              body: { email, code, new_password: password },
            });
            setBusy(false);
            if (err) setError(errorDetail(err));
            else onReset();
          }}
        >
          <div className="space-y-1">
            <Label htmlFor={`${id}-email`}>Email</Label>
            <Input
              id={`${id}-email`}
              type="email"
              autoComplete="username"
              value={email}
              onChange={(e) => setEmail(e.target.value)}
            />
          </div>
          <div className="space-y-1">
            <Label htmlFor={`${id}-code`}>Reset code</Label>
            <Input
              id={`${id}-code`}
              autoComplete="one-time-code"
              placeholder="XXXX-XXXX-XXXX-XXXX"
              value={code}
              onChange={(e) => setCode(e.target.value)}
            />
          </div>
          <div className="space-y-1">
            <Label htmlFor={`${id}-new`}>New password ({PASSWORD_MIN_LENGTH}+ characters)</Label>
            <Input
              id={`${id}-new`}
              type="password"
              autoComplete="new-password"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
            />
          </div>
          <div className="space-y-1">
            <Label htmlFor={`${id}-again`}>New password again</Label>
            <Input
              id={`${id}-again`}
              type="password"
              autoComplete="new-password"
              value={again}
              onChange={(e) => setAgain(e.target.value)}
            />
          </div>
          <Button
            type="submit"
            className="w-full"
            disabled={!!hint || busy}
            aria-describedby={hint ? `${id}-hint` : undefined}
          >
            {busy ? "Saving…" : "Set new password"}
          </Button>
          {hint && (
            <p id={`${id}-hint`} className="text-xs text-muted-foreground">
              {hint}
            </p>
          )}
          <ErrorText>{error}</ErrorText>
          <p className="text-xs text-muted-foreground">
            This signs you in and signs out your other browsers. Your API tokens keep working.
          </p>
        </form>
        <p className="mt-4 text-sm">
          <Link to="/" className="font-medium text-primary hover:underline">
            Back to sign in
          </Link>
        </p>
      </Card>
    </div>
  );
}
