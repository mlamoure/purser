import { useState } from "react";
import { useMutation, useQuery } from "@tanstack/react-query";
import { api, errorDetail } from "../lib/api";
import { Button, Card, CardTitle, ErrorText } from "../components/ui";

/** Where the browser goes next; a seam so tests can watch the redirect. */
export const navigation = { assign: (url: string) => window.location.assign(url) };

/** The consent line of a native client's sign-in (#1330, decision 313).
 * /oauth/authorize keeps the app's request in this browser and sends it
 * here; the person signs in first (password or SSO, which comes back here),
 * then allows or refuses in one line. Allowing hands the app a one-time code
 * on its own loopback address. */
export default function Authorize({ onSignOut }: { onSignOut: () => void }) {
  const [done, setDone] = useState<"allowed" | "refused" | null>(null);
  const [error, setError] = useState<string | null>(null);
  const pending = useQuery({
    queryKey: ["oauth-authorize-request"],
    queryFn: async () => {
      const { data, error: err, response } = await api.GET("/oauth/authorize/request");
      if (response.status === 404) return null;
      if (err) throw new Error(errorDetail(err));
      return data ?? null;
    },
    retry: false,
  });
  const answer = useMutation({
    mutationFn: async (allow: boolean) => {
      const { data, error: err } = await api.POST("/oauth/authorize/request", {
        body: { allow, ...(allow && pending.data?.request_id ? { approve_role_for: pending.data.request_id } : {}) },
      });
      if (err) throw new Error(errorDetail(err));
      return { allow, redirect: data!.redirect_to };
    },
    onSuccess: ({ allow, redirect }) => {
      setDone(allow ? "allowed" : "refused");
      navigation.assign(redirect);
    },
    onError: (e) => setError(e.message),
  });
  const useAnother = async () => {
    await api.POST("/auth/logout");
    onSignOut();
  };

  const request = pending.data;
  return (
    <div className="flex min-h-screen items-center justify-center p-4">
      <Card className="w-full max-w-md">
        <CardTitle className="text-2xl tracking-tight">Sign in an app</CardTitle>
        {pending.isLoading && <p className="text-sm text-muted-foreground">Loading…</p>}
        {pending.isError && <ErrorText>{pending.error.message}</ErrorText>}
        {pending.isSuccess && !request && !done && (
          <p className="text-sm text-muted-foreground">
            No sign-in request is waiting in this browser, or it has expired. Start again from
            the app.
          </p>
        )}
        {request && !done && (
          <div className="space-y-4">
            <p>
              <b>{request.client_name}</b> on <b>{request.device_name}</b> will act as you.
            </p>
            <p className="text-sm text-muted-foreground">
              Signed in as {request.user_email}. You can sign the app out at any time under
              Settings, Signed-in devices.
            </p>
            {request.request_id && (
              <p>
                Only allow a sign-in you started on a device you trust. This app will have
                your account permissions. If you are an administrator, that includes changing
                server settings, managing users and creating API tokens.
              </p>
            )}
            <div className="flex gap-2">
              <Button disabled={answer.isPending} onClick={() => answer.mutate(true)}>
                Allow
              </Button>
              <Button
                variant="outline"
                disabled={answer.isPending}
                onClick={() => answer.mutate(false)}
              >
                Cancel
              </Button>
            </div>
            <button type="button" className="text-sm text-primary hover:underline" onClick={useAnother}>
              Use another account
            </button>
            <ErrorText>{error}</ErrorText>
          </div>
        )}
        {done && (
          <p className="text-sm text-muted-foreground">
            {done === "allowed"
              ? "Done. You can close this window and return to the app."
              : "Cancelled. You can close this window."}
          </p>
        )}
      </Card>
    </div>
  );
}
