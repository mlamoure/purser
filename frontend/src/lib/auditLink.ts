/* A link to the Audit log narrowed to one request. The page opens such a
 * link on every view over all time (#990), so the link names only the
 * request. */

export function auditRequestLink(requestId: string): string {
  return `/settings/audit?${new URLSearchParams({ request_id: requestId })}`;
}
