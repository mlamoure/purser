import { useMemo } from "react";
import { useQuery } from "@tanstack/react-query";
import { encode } from "uqr";
import type { components } from "../api/schema";
import { api, errorDetail } from "../lib/api";
import { CopyButton } from "../pages/wizard/CopyButton";
import { QueryState } from "./QueryState";
import { Card, CardTitle } from "./ui";

type ConnectLink = components["schemas"]["ConnectLinkOut"];

export const connectLinkQuery = {
  queryKey: ["connect-link"],
  queryFn: async (): Promise<ConnectLink> => {
    const { data, error } = await api.GET("/connect");
    if (error) throw new Error(errorDetail(error));
    return data!;
  },
};

/** The link as a QR code, drawn here (#1332): the encoder is bundled, so
 * nothing leaves the page to draw it. Dark modules on a light square in both
 * themes (the qr-* tokens), as phone cameras read best. */
export function QrCode({ text, label }: { text: string; label: string }) {
  const { size, data } = useMemo(() => encode(text, { ecc: "M", border: 2 }), [text]);
  const path = useMemo(() => {
    const parts: string[] = [];
    data.forEach((row, y) =>
      row.forEach((dark, x) => {
        if (dark) parts.push(`M${x} ${y}h1v1h-1z`);
      }),
    );
    return parts.join("");
  }, [data]);
  return (
    <svg
      role="img"
      aria-label={label}
      viewBox={`0 0 ${size} ${size}`}
      shapeRendering="crispEdges"
      className="h-48 w-48 shrink-0 rounded-md"
    >
      <rect width={size} height={size} className="fill-qr-paper" />
      <path d={path} className="fill-qr-module" />
    </svg>
  );
}

/** "Connect a device" (#1332, decision 363): the link a native Purser app
 * pairs with, and its QR code, on Settings -> Agents & API -> Signed-in
 * devices (#1330). */
export default function ConnectDevice() {
  const link = useQuery(connectLinkQuery);
  return (
    <Card>
      <CardTitle>Connect a device</CardTitle>
      <p className="mb-4 text-sm text-muted-foreground">
        To use a Purser app on another computer or a phone, scan this code or open the link
        there. The app then signs in to Purser in your browser.
      </p>
      <QueryState query={link} what="the connection link">
        {(data) => (
          <div className="flex flex-col gap-4 sm:flex-row sm:items-start">
            <QrCode text={data.link} label="QR code of the connection link" />
            <div className="min-w-0 space-y-3 text-sm">
              <code className="block break-all rounded-md bg-muted px-2 py-1.5 font-mono text-xs">
                {data.link}
              </code>
              <CopyButton text={data.link} label="Copy link" showTextOnFailure />
              {data.trust === "purser_ca" ? (
                <>
                  <p className="text-muted-foreground">
                    The app connects to <span className="font-mono">{data.url}</span> and trusts only
                    Purser's own certificate authority, whose fingerprint is in the link:{" "}
                    <span className="break-all font-mono text-xs">{data.fingerprint}</span>. A
                    browser opened at that address warns; keep using this one. Never add Purser's
                    certificate to your computer's, phone's or browser's trusted certificates: it
                    would then be trusted for every website, not only for Purser.
                  </p>
                  <p className="text-muted-foreground">
                    This page reaches you over the network. To check the fingerprint without
                    trusting it, run{" "}
                    <code className="font-mono text-xs">purser admin connect-link</code> on the
                    machine Purser runs on, and compare it with the one the app shows.
                  </p>
                </>
              ) : (
                <p className="text-muted-foreground">
                  The app connects to <span className="font-mono">{data.url}</span> and checks its
                  certificate the ordinary way.
                </p>
              )}
            </div>
          </div>
        )}
      </QueryState>
    </Card>
  );
}
