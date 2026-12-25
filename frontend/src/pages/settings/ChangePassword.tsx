import { useId, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import { api, errorDetail } from "../../lib/api";
import { meQuery } from "../../lib/me";
import { Button, Card, CardTitle, ErrorText, Input, Label } from "../../components/ui";
import { PASSWORD_MIN_LENGTH } from "../ResetPassword";

/** Change my password (#785), on Your account: the current password and the
 * new one twice. The server ends the person's other sign-ins and keeps
 * this one; API tokens keep working, and the card says so. */
export default function ChangePassword() {
  const qc = useQueryClient();
  const me = useQuery({ ...meQuery, enabled: false });
  const hasPassword = (me.data as { user?: { has_password?: boolean } } | null | undefined)?.user
    ?.has_password;
  const [current, setCurrent] = useState("");
  const [next, setNext] = useState("");
  const [again, setAgain] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [done, setDone] = useState<string | null>(null);
  const id = useId();

  const change = useMutation({
    mutationFn: async () => {
      const { data, error: err } = await api.POST("/auth/password", {
        body: { current_password: current, new_password: next },
      });
      if (err) throw new Error(errorDetail(err));
      return data!;
    },
    onSuccess: (data) => {
      setCurrent("");
      setNext("");
      setAgain("");
      setDone(
        data.sessions_ended === 0
          ? "Password changed."
          : `Password changed. ${data.sessions_ended} other sign-in${
              data.sessions_ended === 1 ? " was" : "s were"
            } signed out.`,
      );
      qc.invalidateQueries({ queryKey: ["tokens"] });
    },
    onError: (e) => setError(e.message),
  });

  if (hasPassword === false) {
    return (
      <Card>
        <CardTitle>Password</CardTitle>
        <p className="text-sm text-muted-foreground">
          You sign in through SSO, so you have no Purser password to change.
        </p>
      </Card>
    );
  }

  const hint = !current
    ? "Enter your current password."
    : next.length < PASSWORD_MIN_LENGTH
      ? `The new password needs at least ${PASSWORD_MIN_LENGTH} characters.`
      : next !== again
        ? "The two new passwords are not the same."
        : null;

  return (
    <Card>
      <CardTitle>Change password</CardTitle>
      <p className="mb-4 text-sm text-muted-foreground">
        Your other browsers are signed out; this one stays signed in. Your{" "}
        <Link to="/settings/agents" className="underline">
          API tokens
        </Link>{" "}
        keep working: revoke any you do not recognize. Never chose a password, or forgot it? An
        administrator can give you a{" "}
        <Link to="/reset-password" className="underline">
          one-time code
        </Link>
        .
      </p>
      <form
        className="grid grid-cols-1 gap-4 md:grid-cols-3"
        onSubmit={(e) => {
          e.preventDefault();
          if (hint) return;
          setError(null);
          setDone(null);
          change.mutate();
        }}
      >
        <div className="space-y-1">
          <Label htmlFor={`${id}-current`}>Current password</Label>
          <Input
            id={`${id}-current`}
            type="password"
            autoComplete="current-password"
            value={current}
            onChange={(e) => setCurrent(e.target.value)}
          />
        </div>
        <div className="space-y-1">
          <Label htmlFor={`${id}-new`}>New password</Label>
          <Input
            id={`${id}-new`}
            type="password"
            autoComplete="new-password"
            value={next}
            onChange={(e) => setNext(e.target.value)}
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
        <div className="md:col-span-3">
          <Button
            type="submit"
            disabled={!!hint || change.isPending}
            aria-describedby={hint ? `${id}-hint` : undefined}
          >
            Change password
          </Button>
          {hint && (
            <p id={`${id}-hint`} className="mt-2 text-xs text-muted-foreground">
              {hint}
            </p>
          )}
          {done && (
            <p role="status" className="mt-2 text-sm">
              {done}
            </p>
          )}
          <ErrorText>{error}</ErrorText>
        </div>
      </form>
    </Card>
  );
}
