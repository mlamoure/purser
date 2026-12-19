import { useId, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api, errorDetail } from "../../lib/api";
import { useFormatTimestamp } from "../../lib/clock";
import { meQuery } from "../../lib/me";
import { QueryState } from "../../components/QueryState";
import type { components } from "../../api/schema";
import { Badge, Button, Card, CardTitle, ErrorText, Input, Label, Table, Td, Th } from "../../components/ui";
import { RowMenu } from "../../components/RowMenu";
import { CopyButton } from "../wizard/CopyButton";

type UserOut = components["schemas"]["UserOut"];
type ResetIssued = components["schemas"]["PasswordResetIssued"] & { email: string };

/** GET /users (admin scope), shared with the Settings overview. A 403
 * must read as an error, not as "no users". */
export const usersQuery = {
  queryKey: ["users"],
  queryFn: async () => {
    const { data, error: err } = await api.GET("/users");
    if (err) throw new Error(errorDetail(err));
    return data ?? [];
  },
};

export default function Users() {
  const qc = useQueryClient();
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [role, setRole] = useState("member");
  const [error, setError] = useState<string | null>(null);
  const emailId = useId();
  const passwordId = useId();
  const roleId = useId();
  const hintId = useId();

  const formatTimestamp = useFormatTimestamp();
  const users = useQuery(usersQuery);
  // Why "Add user" is disabled, so it never disables silently. The server
  // takes passwords of at least 8 characters (UserCreate).
  const addHint = !email.trim()
    ? "Enter an email address."
    : password.length < 8
      ? "The password needs at least 8 characters."
      : null;
  const create = useMutation({
    mutationFn: async () => {
      const { error: err } = await api.POST("/users", { body: { email, password, role } });
      if (err) throw new Error(errorDetail(err));
    },
    onSuccess: () => {
      setEmail("");
      setPassword("");
      qc.invalidateQueries({ queryKey: ["users"] });
    },
    onError: (e) => setError(e.message),
  });
  // Admin-only (the page is): frees the account for another SSO identity at
  // the same provider, which sign-in otherwise refuses (#429).
  const [unlinkError, setUnlinkError] = useState<string | null>(null);
  const unlink = useMutation({
    mutationFn: async (u: UserOut) => {
      const { error: err } = await api.DELETE("/users/{user_id}/oidc", {
        params: { path: { user_id: u.id } },
      });
      if (err) throw new Error(errorDetail(err));
    },
    onSuccess: () => qc.invalidateQueries({ queryKey: ["users"] }),
    onError: (e) => setUnlinkError(e.message),
  });
  // A one-time reset code for another user (#785): shown here once, for the
  // admin to hand over; the person chooses the password on the reset page.
  const me = useQuery({ ...meQuery, enabled: false });
  const myId = (me.data as { user?: { id?: string } } | null | undefined)?.user?.id;
  const [issued, setIssued] = useState<ResetIssued | null>(null);
  const [resetError, setResetError] = useState<string | null>(null);
  const reset = useMutation({
    mutationFn: async (u: UserOut) => {
      const { data, error: err } = await api.POST("/users/{user_id}/password-reset", {
        params: { path: { user_id: u.id } },
      });
      if (err) throw new Error(errorDetail(err));
      return { ...data!, email: u.email };
    },
    onSuccess: (data) => {
      setIssued(data);
      qc.invalidateQueries({ queryKey: ["users"] });
    },
    onError: (e) => setResetError(e.message),
  });
  const cancelReset = useMutation({
    mutationFn: async (u: UserOut) => {
      const { error: err } = await api.DELETE("/users/{user_id}/password-reset", {
        params: { path: { user_id: u.id } },
      });
      if (err) throw new Error(errorDetail(err));
    },
    onSuccess: () => {
      setIssued(null);
      qc.invalidateQueries({ queryKey: ["users"] });
    },
    onError: (e) => setResetError(e.message),
  });
  const confirmReset = (u: UserOut) => {
    if (
      window.confirm(
        `Give ${u.email} a one-time reset code? Their browsers are signed out now. Their current password works until they use the code, and their API tokens keep working.`,
      )
    ) {
      setResetError(null);
      reset.mutate(u);
    }
  };

  const confirmUnlink = (u: UserOut) => {
    if (
      window.confirm(
        `Unlink SSO for ${u.email}? Their next SSO sign-in with this verified email links the account again, from any identity.`,
      )
    ) {
      setUnlinkError(null);
      unlink.mutate(u);
    }
  };

  return (
    <div className="space-y-6">
      <Card>
        <CardTitle>Add a user</CardTitle>
        <div className="grid grid-cols-1 gap-4 md:grid-cols-3">
          <div className="space-y-1">
            <Label htmlFor={emailId}>Email</Label>
            <Input id={emailId} type="email" value={email} onChange={(e) => setEmail(e.target.value)} />
          </div>
          <div className="space-y-1">
            <Label htmlFor={passwordId}>Password</Label>
            <Input id={passwordId} type="password" value={password} onChange={(e) => setPassword(e.target.value)} />
          </div>
          <div className="space-y-1">
            <Label htmlFor={roleId}>Role</Label>
            <select
              id={roleId}
              className="h-9 w-full rounded-md border border-border bg-card px-2 text-sm"
              value={role}
              onChange={(e) => setRole(e.target.value)}
            >
              <option value="member">member</option>
              <option value="admin">admin</option>
            </select>
          </div>
        </div>
        <Button
          className="mt-4"
          disabled={!!addHint || create.isPending}
          aria-describedby={addHint ? hintId : undefined}
          onClick={() => {
            setError(null);
            create.mutate();
          }}
        >
          Add user
        </Button>
        {addHint && (
          <p id={hintId} className="mt-2 text-xs text-muted-foreground">
            {addHint}
          </p>
        )}
        <ErrorText>{error}</ErrorText>
      </Card>

      <Card>
        <CardTitle>Users</CardTitle>
        <QueryState query={users} what="users" empty="No users yet.">
          {(rows) => (
            <Table>
              <thead>
                <tr><Th>Email</Th><Th>Role</Th><Th>Auth</Th><Th>Created</Th><Th></Th></tr>
              </thead>
              <tbody>
                {rows.map((u) => (
                  <tr key={u.id}>
                    <Td>{u.email}</Td>
                    <Td><Badge variant={u.role === "admin" ? "green" : "default"}>{u.role}</Badge></Td>
                    <Td className="space-x-1">
                      {u.has_password && <Badge>password</Badge>}
                      {u.has_oidc && <Badge>oidc</Badge>}
                      {u.password_reset_expires_at && <Badge variant="amber">reset code out</Badge>}
                    </Td>
                    <Td className="whitespace-nowrap">{formatTimestamp(u.created_at)}</Td>
                    <Td className="text-right">
                      {/* The user's own actions in one ⋯ menu (#1498, decision 418). */}
                      <RowMenu
                        name={u.email}
                        actions={[
                          ...(u.has_password && u.id !== myId
                            ? [
                                {
                                  key: "reset",
                                  label: "Reset password…",
                                  disabled: reset.isPending,
                                  onSelect: () => confirmReset(u),
                                },
                              ]
                            : []),
                          ...(u.password_reset_expires_at
                            ? [
                                {
                                  key: "cancel-reset",
                                  label: "Cancel reset code",
                                  hint: `The code works until ${formatTimestamp(u.password_reset_expires_at)}`,
                                  disabled: cancelReset.isPending,
                                  onSelect: () => {
                                    setResetError(null);
                                    cancelReset.mutate(u);
                                  },
                                },
                              ]
                            : []),
                          ...(u.has_oidc
                            ? [
                                {
                                  key: "unlink",
                                  label: "Unlink SSO…",
                                  hint: u.oidc_issuer ? `Linked through ${u.oidc_issuer}` : undefined,
                                  destructive: true,
                                  disabled: unlink.isPending,
                                  onSelect: () => confirmUnlink(u),
                                },
                              ]
                            : []),
                        ]}
                      />
                    </Td>
                  </tr>
                ))}
              </tbody>
            </Table>
          )}
        </QueryState>
        <ErrorText>{unlinkError}</ErrorText>
        <ErrorText>{resetError}</ErrorText>
        {issued && (
          <div role="status" className="mt-4 space-y-2 rounded-md border border-border p-3 text-sm">
            <p className="font-medium">Reset code for {issued.email}, shown once:</p>
            <div className="flex flex-wrap items-center gap-2">
              <code className="text-base tracking-wider">{issued.reset_code}</code>
              <CopyButton text={issued.reset_code} label="Copy code" />
            </div>
            <p className="text-muted-foreground">
              Give it to them with this address: <span className="break-all">{issued.reset_url}</span>.
              They enter their email, the code and a new password there; you never see the password.
              The code works once, until {formatTimestamp(issued.expires_at)}.
            </p>
            <Button size="sm" variant="outline" onClick={() => setIssued(null)}>
              Done
            </Button>
          </div>
        )}
      </Card>
    </div>
  );
}
