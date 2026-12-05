import AdminWebhooks from "./AdminWebhooks";
import EventSubscriptions from "./EventSubscriptions";

/** Settings -> Agents & API -> Events (#1052): two supported ways to be told
 * when something happens, under one introduction. The introduction holds
 * what is true of both (what an event is, that polling needs no setup, what
 * a delivery carries) and which to pick; each card keeps only what is its
 * own. A delivery to an agent never carries a payee or a description
 * (`purser/event_catalog.py`), so that line belongs to the Webhooks card. */
export default function Events() {
  return (
    <div className="space-y-6">
      <div className="max-w-prose space-y-2 text-sm text-muted-foreground">
        <p>
          An event is something that happens in your ledger: a bill that is late, a budget line
          that goes over, a bank login that needs you. Purser can send events out in two ways:
        </p>
        <ul className="list-disc space-y-1 pl-5">
          <li>
            <strong className="text-foreground">Event subscriptions</strong> are set up by an
            agent, through its token, when you ask it to watch for something. You only allow the
            address it sends to.
          </li>
          <li>
            <strong className="text-foreground">Webhooks</strong> are set up by you, on this page.
            You choose the events and the address.
          </li>
        </ul>
        <p>
          An agent can also ask Purser what has happened since it last asked. That needs nothing
          set up and is not listed here. An event can carry amounts, dates and accounts, so have
          events sent only to an address you trust.
        </p>
      </div>
      <EventSubscriptions />
      <AdminWebhooks />
    </div>
  );
}
