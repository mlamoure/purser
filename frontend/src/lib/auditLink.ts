/* A link to the Audit log narrowed to one request: the technical view (a
 * change made in the Purser UI is not sharing activity) over all time (the
 * page otherwise shows the last 7 days), so the request's rows are found
 * however old they are. */

export function auditRequestLink(requestId: string, now: Date = new Date()): string {
  const params = new URLSearchParams({
    view: "technical",
    request_id: requestId,
    since: "1970-01-01T00:00:00.000Z",
    until: now.toISOString(),
  });
  return `/settings/audit?${params}`;
}
