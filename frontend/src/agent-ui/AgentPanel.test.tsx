import { screen, waitFor, within } from "@testing-library/react";
import { beforeEach, expect, it, vi } from "vitest";
import { apiMock, mockApi, ok } from "../test/api";
import { renderWithProviders } from "../test/render";
import { AgentProvider, useAgentUi } from "./AgentProvider";
import type { Thread, ThreadChanges, ThreadEntry, ThreadItem } from "./panelClient";
import { createMockAgentUi } from "./testClient";

const at = "2026-12-12T15:00:00Z";
const question: ThreadEntry = {
  id: "message", seq: 1, at, kind: "question", author_name: "Demo member",
  text: "What is this charge?", refs: [], suggested_change: null, mode: "question", outcome: null,
  own: true, worked_seconds: null, in_reply_to: null,
};
const note: ThreadEntry = { ...question, id: "progress", kind: "activity", seq: 2, text: "Read the register" };
const answer: ThreadEntry = {
  id: "answer", seq: 3, at, kind: "answer", author_name: null,
  text: "**Monthly bill**\n\n<em>literal markup</em> [linked words](https://example.com) ![sample image](https://example.com/photo.png)",
  refs: [{ kind: "transaction", id: "earlier", label: "Last month's charge" }],
  suggested_change: "track it as a monthly bill", mode: "question", outcome: "answered",
  own: null, worked_seconds: 2, in_reply_to: question.id,
};
const thread: Thread = {
  id: "request", status: "answered", mode: "question", created_at: at, queued_at: at,
  kinds: ["transaction"], text_preview: question.text, follow_up: false,
  anchors: [
    { kind: "transaction", transaction_id: "tx", label: "Grove Market · $12.40" },
    { kind: "transaction", transaction_id: "other", label: "Maple Store" },
  ],
  view: null, asker_name: question.author_name, prompt: null, prompt_version: "v1",
  claim_id: null, claimed_by: null, claimed_at: null, lease_until: null, working_on: null,
  answered_at: at, outcome: "answered", seen_at: null,
  entries: [question, note, answer],
};
const listItem: ThreadItem = {
  id: thread.id, status: "answered", mode: "question", created_at: at, queued_at: at, kinds: ["transaction"],
  text_preview: question.text, follow_up: false, transaction_ids: ["tx"], seen_at: null, answered_at: at,
  subject: "Grove Market", subject_more: 1, last_text: "Monthly bill", last_from: "agent", last_own: false, last_at: at,
};
const emptyChanges: ThreadChanges = {
  record: [], reported: [], unreported: [], overlap: false,
  answer_record_counts: { answer: 0 }, active_record_count: 0, answer_changed: { answer: 0 },
  active_changed: 0, overlap_answers: [],
};
const client = () => createMockAgentUi({ state: "connected", customName: "Ledger Helper", answeredUnseen: 1 });
const button = (name: string) => screen.getByRole("button", { name });

beforeEach(() => {
  mockApi({ "GET /clock": ok({ timezone: "UTC", ledger_today: "2026-12-12" }) });
});

function Launch() {
  const ui = useAgentUi();
  return <button onClick={() => ui?.openPanel(thread.id)}>Open conversation</button>;
}

it("shows About once, folds the activity notes, marks the answer seen and fills the same composer from a suggestion", async () => {
  let current = thread;
  mockApi({
    "GET /agent-requests": ok([listItem]),
    "GET /agent-requests/{id}": () => ok(current),
    "GET /agent-requests/{id}/changes": ok(emptyChanges),
    "POST /agent-requests/{id}/seen": () => {
      current = { ...current, seen_at: at };
      return ok(current);
    },
    "POST /agent-requests/{id}/reply": () => {
      current = { ...current, status: "queued", mode: "change", seen_at: null };
      return ok(current);
    },
  });
  const { user } = renderWithProviders(<AgentProvider client={client()} isAdmin={false}><p>Register</p></AgentProvider>);
  await user.click(await screen.findByRole("button", { name: "Ledger Helper 1 new answer" }));
  expect(screen.getByRole("heading", { name: "Conversations" })).toBeVisible();
  await user.click(await screen.findByRole("button", { name: /Grove Market.*Monthly bill/ }));
  const panel = await screen.findByRole("dialog", { name: "Ledger Helper" });
  const about = await within(panel).findByRole("region", { name: "About" });
  expect(within(about).getByRole("button", { name: "Grove Market · $12.40" })).toBeVisible();
  expect(within(panel).getAllByText("Grove Market · $12.40")).toHaveLength(1);
  await user.click(within(about).getByText("and 1 more"));
  expect(within(about).getByRole("button", { name: "Maple Store" })).toBeVisible();
  expect(within(panel).getByText("Today")).toBeVisible();
  expect(within(panel).queryByText(/Demo member/)).not.toBeInTheDocument();
  expect(within(panel).getByText("Monthly bill").tagName).toBe("STRONG");
  expect(within(panel).getByText(/<em>literal markup<\/em>/)).toBeVisible();
  expect(within(panel).queryByRole("link")).not.toBeInTheDocument();
  expect(within(panel).queryByRole("img")).not.toBeInTheDocument();
  expect(within(panel).getByRole("button", { name: "Last month's charge" })).toBeVisible();
  expect(within(panel).queryByText("Changed nothing")).not.toBeInTheDocument();
  expect(within(panel).getByText(/Read the register/).closest("details")).not.toHaveAttribute("open");
  await user.click(within(panel).getByText("Worked for 2 seconds", { exact: false }));
  expect(within(panel).getByText(/Read the register/)).toBeVisible();
  await waitFor(() => expect(apiMock.POST).toHaveBeenCalledWith("/agent-requests/{id}/seen", {
    params: { path: { id: "request" } }, body: { answer_id: "answer" },
  }));

  await user.click(button("Have Ledger Helper track it as a monthly bill"));
  const replyBox = within(panel).getByRole("textbox", { name: "What should Ledger Helper change?" });
  expect(replyBox).toHaveValue("track it as a monthly bill");
  expect(replyBox).toHaveFocus();
  await user.click(within(panel).getByRole("button", { name: "Send" }));
  await waitFor(() => expect(apiMock.POST).toHaveBeenCalledWith("/agent-requests/{id}/reply", {
    params: { path: { id: "request" } }, body: { mode: "change", text: "track it as a monthly bill" },
  }));
});

it("gives two answers their own entities, fields, overlap, report and history", async () => {
  const changeAnswer = { ...answer, mode: "change" as const, suggested_change: null };
  const second = { ...changeAnswer, id: "second", seq: 5, text: "Updated the schedule." };
  const change = { ...thread, mode: "change", seen_at: at, entries: [
    { ...question, mode: "change" }, { ...changeAnswer, refs: [{ kind: "transaction", id: "tx", label: "Grove Market" }] },
    { ...question, id: "follow-up", seq: 4, kind: "reply", own: false, author_name: "Another person" }, second,
  ] };
  const firstRecord = {
    audit_id: "record1", seq: 1, at, entity_type: "transaction", entity_id: "tx", action: "transaction.categorize",
    before: { category: "Uncategorized" }, after: { category: "Groceries" },
    undo: { tool: "update_transaction", arguments: { category: "Uncategorized" } },
    answer_id: "answer", label: "Grove Market",
  };
  const changes: ThreadChanges = {
    ...emptyChanges,
    reported: [
      { answer_id: "answer", kind: "transaction", id: "tx", label: "Grove Market", note: "Moved to Groceries", not_found: false },
      { answer_id: "answer", kind: "payee", id: "alias", label: null, note: "Applied the rename.", not_found: false },
    ],
    record: [
      firstRecord,
      { ...firstRecord, audit_id: "record2", seq: 2, before: { memo: "First" }, after: { memo: "Second" },
        action: "transaction.memo", undo: { tool: "set_memo", arguments: { memo: "First" } } },
      {
        audit_id: "record3", seq: 3, at, entity_type: "schedule", entity_id: "bill", action: "schedule.update",
        before: { amount: "-12.40" }, after: { amount: "-15.00" }, undo: null, answer_id: "second", label: "Market plan",
      },
    ],
    answer_record_counts: { answer: 2, second: 1 }, answer_changed: { answer: 1, second: 1 },
    overlap: true, overlap_answers: ["answer"],
  };
  mockApi({ "GET /agent-requests/{id}": ok(change), "GET /agent-requests/{id}/changes": ok(changes) });
  const { user } = renderWithProviders(<AgentProvider client={client()} isAdmin={false}><Launch /></AgentProvider>);
  await user.click(button("Open conversation"));
  const [first, later] = await screen.findAllByRole("article", { name: "Agent answer" });
  const transactions = await within(first).findByRole("region", { name: "Changed 1 transaction" });
  const schedules = within(later).getByRole("region", { name: "Changed 1 schedule" });
  expect(within(first).queryByRole("button", { name: "Grove Market" })).not.toBeInTheDocument();
  expect(within(transactions).getByText("Uncategorized", { selector: "del span" })).toBeVisible();
  expect(within(transactions).getByText("Groceries", { selector: "dd span" })).toBeVisible();
  expect(within(schedules).getByText("not reported")).toBeVisible();
  expect(within(schedules).getByText("-12.40", { selector: "del span" })).toBeVisible();
  expect(within(schedules).queryByText("Grove Market")).not.toBeInTheDocument();
  await user.click(within(transactions).getByText("Details", { exact: false }));
  expect(within(transactions).getByText("Moved to Groceries")).toBeVisible();
  expect(within(transactions).getByText("Payee · alias")).toBeVisible();
  expect(within(transactions).getByText(/other requests at the same time/)).toBeVisible();
  expect(within(transactions).getByText(/edit the transaction back/)).toBeVisible();
  expect(transactions).not.toHaveTextContent("set_memo");
  expect(within(transactions).getAllByText(/To undo,/)).toHaveLength(1);
  expect(within(transactions).getAllByRole("button", { name: "Transaction history" })).toHaveLength(2);
  await user.click(within(schedules).getByText("Details", { exact: false }));
  expect(within(schedules).getByText("No changes reported.")).toBeVisible();
  expect(within(schedules).queryByText(/other requests at the same time/)).not.toBeInTheDocument();
  expect(screen.getByText(/Another person/)).toBeVisible();
});

it("names an agent's change of tags and how to undo it", async () => {
  const change = { ...thread, mode: "change", seen_at: at, entries: [
    { ...question, mode: "change" }, { ...answer, mode: "change" as const, suggested_change: null },
  ] };
  const record = {
    audit_id: "tags", seq: 1, at, entity_type: "transaction", entity_id: "tx", action: "transaction.tags",
    before: { tags: ["Gift"] }, after: { tags: ["Gift", "Maine trip"] },
    undo: { tool: "set_tags", arguments: { transaction_ids: ["tx"], remove: ["id-maine"] } },
    answer_id: "answer", label: "Grove Market",
  };
  mockApi({
    "GET /agent-requests/{id}": ok(change),
    "GET /agent-requests/{id}/changes": ok({
      ...emptyChanges,
      record: [record, { ...record, audit_id: "new", seq: 2, entity_type: "tag", entity_id: "id-maine", action: "tag.create",
        before: null, after: { name: "Maine trip" }, undo: null, label: null }],
      answer_record_counts: { answer: 2 }, answer_changed: { answer: 2 },
    }),
  });
  const { user } = renderWithProviders(<AgentProvider client={client()} isAdmin={false}><Launch /></AgentProvider>);
  await user.click(button("Open conversation"));
  const box = await screen.findByRole("region", { name: "Changed 2 items" });
  expect(within(box).getAllByText("Maine trip", { selector: "dd span" })[0]).toBeVisible();
  await user.click(within(box).getByText("Details", { exact: false }));
  expect(within(box).getByText("To undo, change the transaction's tags back to the previous ones.")).toBeVisible();
});

it.each([[1, "Changed 1 tag"], [2, "Changed 2 tags"]])("counts %i changed tags by name", async (count, headline) => {
  const change = { ...thread, mode: "change", seen_at: at, entries: [
    { ...question, mode: "change" }, { ...answer, mode: "change" as const, suggested_change: null },
  ] };
  const record = Array.from({ length: count }, (_, i) => ({
    audit_id: `tag-${i}`, seq: i + 1, at, entity_type: "tag", entity_id: `id-${i}`, action: "tag.create",
    before: null, after: { name: `Example ${i}` }, undo: null, answer_id: "answer", label: null,
  }));
  mockApi({
    "GET /agent-requests/{id}": ok(change),
    "GET /agent-requests/{id}/changes": ok({
      ...emptyChanges, record, answer_record_counts: { answer: count }, answer_changed: { answer: count },
    }),
  });
  const { user } = renderWithProviders(<AgentProvider client={client()} isAdmin={false}><Launch /></AgentProvider>);
  await user.click(button("Open conversation"));
  expect(await screen.findByRole("region", { name: headline })).toBeVisible();
});

it("shows only the latest working note and counts from the open conversation", async () => {
  const working = { ...thread, status: "claimed", mode: "change", claimed_at: at, working_on: question.id,
    entries: [question, note, { ...note, id: "note-two", seq: 3, text: "Checking the payment" }] };
  mockApi({
    "GET /agent-requests/{id}": ok(working),
    "GET /agent-requests/{id}/changes": ok({ ...emptyChanges, active_changed: 2, active_record_count: 3 }),
  });
  const { user } = renderWithProviders(<AgentProvider client={client()} isAdmin={false}><Launch /></AgentProvider>);
  await user.click(button("Open conversation"));
  const panel = await screen.findByRole("dialog", { name: "Ledger Helper" });
  expect(await within(panel).findByText("Checking the payment · 2 changed so far")).toBeVisible();
  expect(within(panel).queryByText("Read the register")).not.toBeInTheDocument();
  expect(within(panel).getByRole("button", { name: "Back to Conversations, 1 new answer" })).toBeVisible();
});

it("reaches an older new answer and resends a cleared conversation", async () => {
  const open = Array.from({ length: 30 }, (_, index) => ({
    ...listItem, id: `open-${index}`, status: "queued", last_text: `Waiting ${index}`, last_from: "person", last_own: true,
  }));
  const closed = { ...thread, status: "cleared", entries: [question], answered_at: null };
  const replacement = { ...closed, id: "replacement", status: "queued",
    entries: [{ ...question, id: "new-question", text: "Please review the latest question." }] };
  mockApi({
    "GET /agent-requests": ({ params }) => ok(params?.query?.before_open ? [listItem, { ...listItem, id: "closed", status: "cleared", subject: "Closed" }] : open),
    "GET /agent-requests/{id}": ({ params }) => ok(params?.path?.id === "closed" ? closed : replacement),
    "POST /agent-requests/{id}/resend": ok(replacement, 201),
  });
  const { user } = renderWithProviders(<AgentProvider client={client()} isAdmin={false}><div /></AgentProvider>);
  await user.click(await screen.findByRole("button", { name: "Ledger Helper 1 new answer" }));
  expect(await screen.findByText("You: Waiting 0")).toBeVisible();
  expect(screen.queryByText("New answer")).not.toBeInTheDocument();
  await user.click(button("Show older"));
  expect(await screen.findByText("New answer")).toBeVisible();
  await user.click(screen.getByRole("button", { name: /Closed.*Cleared/ }));
  expect(await screen.findByText("This request was cleared.")).toBeVisible();
  expect(screen.queryByRole("textbox")).not.toBeInTheDocument();
  await user.click(button("Resend"));
  expect(await screen.findByText("Please review the latest question.")).toBeVisible();
});

it("quotes the message being answered above the page, excludes its answer and dismisses the line on open", async () => {
  const uiClient = client();
  vi.spyOn(uiClient, "send").mockResolvedValue({ id: "request" });
  const change = { ...question, mode: "change" as const, text: "Update the register.\nPlease use these values." };
  const completion = { ...answer, mode: "change" as const, text: "I updated the register." };
  const later = { ...question, kind: "reply", id: "later", text: "Unrelated follow-up", seq: 3 };
  const working = { ...thread, status: "claimed", claimed_at: at, working_on: question.id, entries: [change, note, later] };
  let current: unknown = working;
  mockApi({
    "GET /agent-requests/{id}": () => ok(current),
    "GET /agent-requests": ok([listItem]),
    "GET /agent-requests/{id}/changes": ok({ ...emptyChanges, active_changed: 2, answer_changed: { answer: 1 } }),
  });
  function StartChange() {
    const ui = useAgentUi();
    return <button type="button" onClick={() => ui?.startConversation(
      [{ anchor: { kind: "page", route: "/", title: "Overview" }, label: "Overview" }],
      "change", "Update the register.",
    )}>Start change</button>;
  }
  const { user, queryClient } = renderWithProviders(<AgentProvider client={uiClient} isAdmin={false}><StartChange /></AgentProvider>);
  await user.click(button("Start change"));
  await user.click(await screen.findByRole("button", { name: "Send" }));
  expect(await screen.findByText("Read the register · 2 changed so far")).toBeVisible();
  expect(screen.queryByRole("button", { name: "Show" })).not.toBeInTheDocument();
  await user.click(button("Close agent panel"));
  expect(await screen.findByText("Ledger Helper is working on “Update the register.” · 2 changed so far")).toBeVisible();
  current = { ...thread, seen_at: at, entries: [change, note, later, { ...completion, seq: 4 }] };
  await queryClient.invalidateQueries({ queryKey: ["agent-requests"] });
  expect(await screen.findByText("Ledger Helper finished “Update the register.” · changed 1")).toBeVisible();
  expect(screen.queryByText(completion.text)).not.toBeInTheDocument();
  await user.click(button("Show"));
  expect(await screen.findByText(completion.text)).toBeVisible();
  await user.click(button("Close agent panel"));
  expect(screen.queryByRole("button", { name: "Show" })).not.toBeInTheDocument();
});

it("shows a report without a record, and gives an empty change request its own label", async () => {
  mockApi({
    "GET /agent-requests/{id}": ok({ ...thread, seen_at: at, entries: [
      question,
      { ...answer, mode: "change", suggested_change: null },
      { ...question, id: "second-request", seq: 4, kind: "reply" },
      { ...answer, id: "second", seq: 5, mode: "change", text: "No update needed.", suggested_change: null },
    ] }),
    "GET /agent-requests/{id}/changes": ok({
      ...emptyChanges, answer_changed: { answer: 0, second: 0 },
      reported: [{ answer_id: "answer", kind: "transaction", id: "tx", label: "Grove Market", note: "Updated the category", not_found: false }],
    }),
  });
  const { user } = renderWithProviders(<AgentProvider client={client()} isAdmin={false}><Launch /></AgentProvider>);
  await user.click(button("Open conversation"));
  const reported = await screen.findByRole("region", { name: "Ledger Helper reported 1 changes" });
  await user.click(within(reported).getByRole("button", { name: "Details" }));
  expect(within(reported).getByText("Updated the category")).toBeVisible();
  expect(within(reported).getByText("No changes recorded.")).toBeVisible();
  const [, later] = screen.getAllByRole("article", { name: "Agent answer" });
  expect(within(later).getByText("Changed nothing")).toBeVisible();
  expect(within(later).queryByText("Updated the category")).not.toBeInTheDocument();
});

it("summarizes at most five entities and keeps an entity without a visible diff", async () => {
  mockApi({
    "GET /agent-requests/{id}": ok({ ...thread, seen_at: at }),
    "GET /agent-requests/{id}/changes": ok({
      ...emptyChanges, answer_changed: { answer: 6 },
      record: Array.from({ length: 6 }, (_, index) => ({
        audit_id: `audit-${index}`, seq: index, at, entity_type: "transaction", entity_id: `entity-${index}`,
        action: "transaction.memo", before: { memo: "Same" }, after: { memo: "Same" },
        undo: null, answer_id: "answer", label: `Named row ${index + 1}`,
      })),
    }),
  });
  const { user } = renderWithProviders(<AgentProvider client={client()} isAdmin={false}><Launch /></AgentProvider>);
  await user.click(button("Open conversation"));
  const changed = await screen.findByRole("region", { name: "Changed 6 transactions" });
  expect(within(changed).getByText("Named row 1")).toBeVisible();
  expect(within(changed).queryByText("Same")).not.toBeInTheDocument();
  expect(within(changed).getByText("and 1 more")).toBeVisible();
  expect(within(changed).queryByText("Named row 6")).not.toBeInTheDocument();
  await user.click(within(changed).getByRole("button", { name: "Details" }));
  expect(within(changed).getByText("Named row 6 · memo")).toBeVisible();
});
