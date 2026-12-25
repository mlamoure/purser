import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import { api, errorDetail } from "../../lib/api";
import { useFormatTimestamp } from "../../lib/clock";
import { useIsAdmin } from "../../lib/useIsAdmin";
import { QueryState } from "../../components/QueryState";
import { Badge, Button, Card, CardTitle, ErrorText, Input, Table, Td, Th } from "../../components/ui";
import type { components } from "../../api/schema";
import ConnectDevice from "../../components/ConnectDevice";

type Device = components["schemas"]["GrantOut"];

/** GET /oauth/grants: every browser and app signed in as you, or for an
 * admin as anyone (#1330). */
export const devicesQuery = {
  queryKey: ["oauth-grants"],
  queryFn: async () => {
    const { data, error } = await api.GET("/oauth/grants");
    if (error) throw new Error(errorDetail(error));
    return data ?? [];
  },
};

/** Where the browser goes after it signs itself out; a seam for tests. */
export const afterSignOut = { go: () => window.location.assign("/") };

function revokePrompt(d: Device, admin: boolean): string {
  if (d.is_current) return "Sign out this browser?";
  const whose = admin ? ` (${d.user_email})` : "";
  return `Sign out ${d.client_name} on ${d.device_name}${whose}? It must sign in again to reach Purser.`;
}

function DeviceName({ device }: { device: Device }) {
  const qc = useQueryClient();
  const [editing, setEditing] = useState(false);
  const [name, setName] = useState(device.device_name);
  const [error, setError] = useState<string | null>(null);
  const rename = useMutation({
    mutationFn: async () => {
      const { error: err } = await api.PATCH("/oauth/grants/{grant_id}", {
        params: { path: { grant_id: device.id } },
        body: { device_name: name },
      });
      if (err) throw new Error(errorDetail(err));
    },
    onSuccess: () => {
      setEditing(false);
      qc.invalidateQueries({ queryKey: devicesQuery.queryKey });
    },
    onError: (e) => setError(e.message),
  });

  if (!editing) {
    return (
      <div className="space-x-2">
        <span className="font-medium">{device.device_name}</span>
        {device.is_current && <Badge variant="green">this browser</Badge>}
        <button
          type="button"
          className="text-xs text-primary hover:underline"
          onClick={() => {
            setName(device.device_name);
            setEditing(true);
          }}
        >
          Rename
        </button>
        <div className="text-xs text-muted-foreground">{device.client_name}</div>
      </div>
    );
  }
  return (
    <form
      className="flex items-center gap-2"
      onSubmit={(e) => {
        e.preventDefault();
        setError(null);
        rename.mutate();
      }}
    >
      <Input
        aria-label="Device name"
        value={name}
        maxLength={100}
        onChange={(e) => setName(e.target.value)}
      />
      <Button size="sm" type="submit" disabled={!name.trim() || rename.isPending}>
        Save
      </Button>
      <Button size="sm" type="button" variant="outline" onClick={() => setEditing(false)}>
        Cancel
      </Button>
      <ErrorText>{error}</ErrorText>
    </form>
  );
}

/** Every signed-in browser and app, with when it was last used and a way to
 * sign it out (#1330). An admin sees every user's. */
export function DevicesCard() {
  const qc = useQueryClient();
  const isAdmin = useIsAdmin();
  const formatTimestamp = useFormatTimestamp();
  const fmtWhen = (iso: string | null | undefined) => (iso ? formatTimestamp(iso) : "never");
  const devices = useQuery(devicesQuery);
  const [error, setError] = useState<string | null>(null);

  const revoke = async (d: Device) => {
    if (!window.confirm(revokePrompt(d, isAdmin))) return;
    setError(null);
    const { error: err } = await api.DELETE("/oauth/grants/{grant_id}", {
      params: { path: { grant_id: d.id } },
    });
    if (err) {
      setError(`Could not sign it out: ${errorDetail(err)}`);
      return;
    }
    if (d.is_current) {
      afterSignOut.go();
      return;
    }
    qc.invalidateQueries({ queryKey: devicesQuery.queryKey });
  };

  const rows = devices.data ?? [];
  return (
    <Card>
      <CardTitle>Signed-in devices</CardTitle>
      <p className="mb-4 text-sm text-muted-foreground">
        Every browser and app signed in to Purser{isAdmin ? ", for every user" : " as you"}.
        Signing one out ends its access at once; it must sign in again. An app you allow
        has your account permissions
        {isAdmin
          ? ", including changing server settings, managing users and creating API tokens. "
          : ". "}
        Older app sign-ins keep their original limits until you sign in again. Your password is
        on{" "}
        <Link to="/settings/account" className="underline">
          Your account
        </Link>
        .
      </p>
      <Table>
        <thead>
          <tr>
            <Th>Device</Th>
            {isAdmin && <Th>User</Th>}
            <Th>Signed in</Th>
            <Th>Last used</Th>
            <Th />
          </tr>
        </thead>
        <tbody>
          {rows.map((d) => (
            <tr key={d.id}>
              <Td>
                <DeviceName device={d} />
              </Td>
              {isAdmin && <Td>{d.user_email}</Td>}
              <Td>{fmtWhen(d.created_at)}</Td>
              <Td>{fmtWhen(d.last_used_at)}</Td>
              <Td>
                <Button
                  size="sm"
                  variant={d.is_current ? "outline" : "destructive"}
                  onClick={() => revoke(d)}
                >
                  {d.is_current ? "Sign out" : "Revoke"}
                </Button>
              </Td>
            </tr>
          ))}
        </tbody>
      </Table>
      <QueryState
        query={devices}
        what="signed-in devices"
        empty="No signed-in devices."
        isEmpty={() => rows.length === 0}
      />
      <ErrorText>{error}</ErrorText>
    </Card>
  );
}

/** Settings -> Agents & API -> Signed-in devices (#1330): the devices signed
 * in as you, and connecting another one (#1332). */
export default function SignedInDevices() {
  return (
    <div className="space-y-6">
      <DevicesCard />
      <ConnectDevice />
    </div>
  );
}
