import { useId, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useNavigate } from "react-router-dom";
import { api, errorDetail } from "../../lib/api";
import { useFormatTimestamp } from "../../lib/clock";
import { meQuery } from "../../lib/me";
import { QueryState } from "../../components/QueryState";
import type { components } from "../../api/schema";
import { Badge, Button, Card, CardTitle, ErrorText, Input, Label, Table, Td, Th } from "../../components/ui";
import { RowMenu } from "../../components/RowMenu";
import { Hint } from "../../components/Tooltip";
import { CopyButton } from "../wizard/CopyButton";

type UserOut = components["schemas"]["UserOut"];
/** A one-time code just issued, for a user just added or for a reset. */
type IssuedCode = {
  why: "added" | "reset";
  email: string;
  code: string;
  url: string;
  expiresAt: string;
};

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

/** The code to hand over, shown once (#785, #1556): the same panel for a new
 * user and for a reset, where only what became of the old password differs. */
function CodePanel({ issued, onDone }: { issued: IssuedCode; onDone: () => void }) {
  const formatTimestamp = useFormatTimestamp();
  return (
    <div role="status" className="mt-4 space-y-2 rounded-md border border-border p-3 text-sm">
      <p className="font-medium">One-time code for {issued.email}, shown once:</p>
      <div className="flex flex-wrap items-center gap-2">
        <code className="text-base tracking-wider">{issued.code}</code>
        <CopyButton text={issued.code} label="Copy code" />
      </div>
      <p>
        {issued.why === "reset"
          ? "Their old password no longer works, and they were signed out everywhere."
          : "They have no password until they use this code."}{" "}
        Give them this code and this address: <span className="break-all">{issued.url}</span>
      </p>
      <p className="text-muted-foreground">
        There they enter their email, the code and a password of their choice; you never see the
        password. The code works once, until {formatTimestamp(issued.expiresAt)}. If it expires or
        gets lost, choose Reset password… on their row for a new one.
      </p>
      <Button size="sm" variant="outline" onClick={onDone}>
        Done
      </Button>
    </div>
  );
}

export default function Users() {
  const qc = useQueryClient();
  const navigate = useNavigate();
  const [email, setEmail] = useState("");
  const [role, setRole] = useState("member");
  const [error, setError] = useState<string | null>(null);
  const emailId = useId();
  const roleId = useId();
  const hintId = useId();

  const formatTimestamp = useFormatTimestamp();
  const users = useQuery(usersQuery);
  const [issued, setIssued] = useState<IssuedCode | null>(null);
  // Why "Add user" is disabled, so it never disables silently.
  const addHint = !email.trim() ? "Enter an email address." : null;
  // The answer carries a one-time code (#1556): the new person chooses their
  // own password with it.
  const create = useMutation({
    mutationFn: async () => {
      const { data, error: err } = await api.POST("/users", {
        body: { email, role, sso_only: false },
      });
      if (err) throw new Error(errorDetail(err));
      return data!;
    },
    onSuccess: (data) => {
      setEmail("");
      setIssued({
        why: "added",
        email: data.email,
        code: data.reset_code!,
        url: data.reset_url!,
        expiresAt: data.expires_at!,
      });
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
  // Reset another user's password (#785, #1556): it ends their old password
  // and answers with a one-time code to hand over, shown here once.
  const me = useQuery({ ...meQuery, enabled: false });
  const myId = (me.data as { user?: { id?: string } } | null | undefined)?.user?.id;
  const [resetError, setResetError] = useState<string | null>(null);
  const reset = useMutation({
    mutationFn: async (u: UserOut) => {
      const { data, error: err } = await api.POST("/users/{user_id}/password-reset", {
        params: { path: { user_id: u.id } },
      });
      if (err) throw new Error(errorDetail(err));
      return {
        why: "reset" as const,
        email: u.email,
        code: data!.reset_code,
        url: data!.reset_url,
        expiresAt: data!.expires_at,
      };
    },
    onSuccess: (data) => {
      setIssued(data);
      qc.invalidateQueries({ queryKey: ["users"] });
    },
    onError: (e) => setResetError(e.message),
  });
  const confirmReset = (u: UserOut) => {
    if (
      window.confirm(
        `Reset the password of ${u.email}? Their old password stops working and they are signed out everywhere, at once. You get a one-time code to give them, and they choose a new password with it. Their API tokens keep working.`,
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
        <p className="mb-4 text-sm text-muted-foreground">
          You get a one-time code to give them. They choose their own password with it.
        </p>
        <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
          <div className="space-y-1">
            <Label htmlFor={emailId}>Email</Label>
            <Input id={emailId} type="email" value={email} onChange={(e) => setEmail(e.target.value)} />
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
        {issued?.why === "added" && <CodePanel issued={issued} onDone={() => setIssued(null)} />}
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
                      {/* Until they use their code, no password of theirs works. */}
                      {u.has_password && !u.password_reset_expires_at && <Badge>password</Badge>}
                      {u.has_oidc && <Badge>oidc</Badge>}
                      {u.password_reset_expires_at && (
                        <Hint
                          focusable
                          text={
                            new Date(u.password_reset_expires_at) <= new Date()
                              ? "Their last one-time code expired unused. If they cannot sign in, choose Reset password… for a new one."
                              : `They have a one-time code, which works until ${formatTimestamp(u.password_reset_expires_at)}`
                          }
                        >
                          <Badge variant="amber">
                            {new Date(u.password_reset_expires_at) <= new Date() ? "code expired" : "code not used yet"}
                          </Badge>
                        </Hint>
                      )}
                    </Td>
                    <Td className="whitespace-nowrap">{formatTimestamp(u.created_at)}</Td>
                    <Td className="text-right">
                      {/* The user's own actions in one ⋯ menu (#1498, decision 418). */}
                      <RowMenu
                        name={u.email}
                        actions={[
                          ...(u.has_password && u.id === myId
                            ? [
                                {
                                  key: "change-password",
                                  label: "Change password…",
                                  onSelect: () => navigate("/settings/account"),
                                },
                              ]
                            : []),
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
        {issued?.why === "reset" && <CodePanel issued={issued} onDone={() => setIssued(null)} />}
      </Card>
    </div>
  );
}
