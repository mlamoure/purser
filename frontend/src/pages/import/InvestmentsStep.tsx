import { Badge, Button, Input } from "../../components/ui";
import { formatDate } from "../../lib/dates";
import { isCreate, selectClass, type AccountOut, type InvestmentAccount, type Preview, type Request } from "./model";
import { Footer, Notice, count, n } from "./parts";

const CREATE = "__create__";
const SKIP = "__skip__";

/** Step 4 (a Quicken file with investment accounts): where each goes, a
 * symbol for each held security the file gives no usable ticker, and the
 * splits Quicken downloaded but nobody entered, as notes. Purser imports
 * what each account held day by day, the file's prices and the account's
 * cash; not each buy and sell. */
export function InvestmentsStep({
  preview,
  current,
  request,
  accounts,
  admin,
  busy,
  onChange,
  onBack,
  onNext,
}: {
  preview: Preview;
  current: Preview | null;
  request: Request;
  accounts: AccountOut[];
  admin: boolean;
  busy: boolean;
  onChange: (next: Request) => void;
  onBack: () => void;
  onNext: () => void;
}) {
  const half = preview.investments;
  const rows = (half?.accounts ?? []).filter((a) => a.share_changes > 0 || a.cash_lines > 0);
  const brokerage = accounts.filter((a) => a.type === "brokerage" && !a.is_virtual);
  const plans = new Map((current?.investments?.accounts ?? []).map((a) => [a.file_account, a.plan]));
  const investments = request.investments ?? { security_map: {}, skip_providers: [] };
  const isMapped = (name: string) => {
    const t = request.account_map[name];
    return t !== null && t !== undefined;
  };
  // What the API says needs a symbol, under the request it counted: the
  // securities of each mapped account's plan (#1127 review).
  const needed = new Set(
    (current?.investments?.accounts ?? [])
      .filter((a) => isMapped(a.file_account))
      .flatMap((a) => a.plan?.needs_symbol ?? []),
  );
  const needSymbol = (current?.investments?.securities ?? []).filter((s) => needed.has(s.security));
  const missing = needSymbol.filter((s) => !(investments.security_map?.[s.security] ?? "").trim());
  // Decision 204 (7): only an admin creates a holdings account (the
  // preview's requires_admin); a member may map to an existing one.
  const memberHeld =
    !admin && rows.some((r) => typeof request.account_map[r.file_account] === "object" && request.account_map[r.file_account] !== null);
  const held = rows.reduce((total, a) => total + a.securities, 0);

  const setTarget = (name: string, value: string) =>
    onChange({
      ...request,
      account_map: {
        ...request.account_map,
        [name]:
          value === SKIP
            ? null
            : value === CREATE
              ? { create: { name, type: "brokerage" } }
              : value,
      },
    });
  const setInvestments = (change: Partial<typeof investments>) =>
    onChange({ ...request, investments: { ...investments, ...change } });

  function valueOf(row: InvestmentAccount): string {
    const target = request.account_map[row.file_account];
    if (target === null || target === undefined) return SKIP;
    return isCreate(target) ? CREATE : target;
  }

  function comesAcross(row: InvestmentAccount) {
    if (valueOf(row) === SKIP) return <span className="text-sm text-muted-foreground">Nothing: left out</span>;
    const plan = plans.get(row.file_account);
    const splits = (half?.downloaded_splits ?? []).filter((s) => s.file_account === row.file_account);
    return (
      <>
        <div className="text-sm">
          {count(row.securities, "security", "securities")}, {count(row.share_changes, "share-count change")}
          {row.cash_lines ? `; ${count(row.cash_lines, "cash row")}` : ""}
        </div>
        {plan?.cutoff && (
          <div className="mt-0.5 text-xs text-muted-foreground">
            Holdings before {formatDate(plan.cutoff)} come from the file, from then on from the feed.
          </div>
        )}
        {splits.map((s) => (
          <div key={`${s.security}-${s.on}`} className="mt-0.5 text-xs text-muted-foreground">
            Quicken downloaded a {s.ratio} split of {s.symbol ?? s.security} on {formatDate(s.on)} that the file
            never entered. The share counts import as typed; record the split afterwards if it happened.
          </div>
        ))}
        {(plan?.conflicts ?? []).map((c) => (
          <div key={`${c.security}-${c.reason}`} className="mt-0.5 text-xs text-warning">
            {c.detail}
          </div>
        ))}
        {(plan?.cutoff_notes ?? []).map((c) => (
          <div key={`${c.symbol}-${c.note}`} className="mt-0.5 text-xs text-warning">
            At the cutoff, {c.detail}
          </div>
        ))}
      </>
    );
  }

  return (
    <div>
      <h2 data-step-heading tabIndex={-1} className="mb-1 text-base font-semibold focus:outline-none">
        Investment accounts
      </h2>
      <p className="mb-3 text-sm text-muted-foreground">
        {n(rows.length)} account{rows.length === 1 ? "" : "s"} holding {count(held, "security", "securities")}. Purser imports what each
        account held day by day, the prices in the file and the account's cash; it does not import each buy and sell.
      </p>
      <div className="overflow-x-auto">
        <table className="w-full text-sm">
          <thead>
            <tr>
              <th className="w-[24%] border-b border-border px-3 py-2 text-left font-medium text-muted-foreground">
                Quicken account
              </th>
              <th className="w-[30%] border-b border-border px-3 py-2 text-left font-medium text-muted-foreground">
                Into Purser account
              </th>
              <th className="border-b border-border px-3 py-2 text-left font-medium text-muted-foreground">
                What comes across
              </th>
            </tr>
          </thead>
          <tbody>
            {rows.map((row) => {
              const value = valueOf(row);
              const target = brokerage.find((a) => a.path === value);
              return (
                <tr key={row.file_account}>
                  <td className="border-b border-border px-3 py-2 align-top">
                    <div className="font-semibold">{row.file_account}</div>
                    <div className="mt-0.5 text-xs text-muted-foreground">
                      {row.quicken_type}
                      {row.closed ? ` · closed ${row.closed_on?.slice(0, 4) ?? ""}` : ""}
                    </div>
                  </td>
                  <td className="border-b border-border px-3 py-2 align-top">
                    <select
                      aria-label={`Into Purser account for ${row.file_account}`}
                      className={selectClass}
                      value={value}
                      disabled={busy}
                      onChange={(e) => setTarget(row.file_account, e.target.value)}
                    >
                      <option value={CREATE}>Create new: {row.file_account}</option>
                      {brokerage.map((a) => (
                        <option key={a.id} value={a.path}>
                          {a.name}
                        </option>
                      ))}
                      <option value={SKIP}>Leave out</option>
                    </select>
                    <div className="mt-0.5 flex items-center gap-1.5 text-xs text-muted-foreground">
                      {value === CREATE && "Holdings you enter yourself"}
                      {value === SKIP && "Transfers into it import as one-sided rows"}
                      {target && (row.suggested_path === target.path ? "Same name" : "Chosen")}
                      {target?.connection_id && (
                        <Badge variant="green" className="px-1.5 py-0">
                          Bank feed
                        </Badge>
                      )}
                    </div>
                  </td>
                  <td className="border-b border-border px-3 py-2 align-top">{comesAcross(row)}</td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>

      {needSymbol.length > 0 && (
        <fieldset className="mt-4 space-y-2">
          <legend className="text-sm font-semibold">Securities with no ticker</legend>
          <p className="text-xs text-muted-foreground">
            Give each a symbol to record it under. Tick “I'll enter its prices” for one no price service knows (a
            plan's own fund): Purser then never asks for its prices.
          </p>
          {needSymbol.map((s) => {
            const symbol = investments.security_map?.[s.security] ?? "";
            const byHand = investments.skip_providers.includes(symbol.trim().toUpperCase()) && !!symbol.trim();
            return (
              <div key={s.security} className="flex flex-wrap items-center gap-2 text-sm">
                <span className="min-w-44">{s.security}</span>
                <Input
                  aria-label={`Symbol for ${s.security}`}
                  placeholder="Symbol"
                  className="h-8 w-32 text-sm"
                  value={symbol}
                  onChange={(e) => {
                    const next = e.target.value;
                    const skip = investments.skip_providers.filter((x) => x !== symbol.trim().toUpperCase());
                    const map = { ...investments.security_map, [s.security]: next };
                    if (!next.trim()) delete map[s.security];
                    setInvestments({
                      security_map: map,
                      skip_providers: byHand && next.trim() ? [...skip, next.trim().toUpperCase()] : skip,
                    });
                  }}
                />
                <label className="flex items-center gap-1.5 whitespace-nowrap">
                  <input
                    type="checkbox"
                    disabled={!symbol.trim()}
                    checked={byHand}
                    onChange={(e) => {
                      const sym = symbol.trim().toUpperCase();
                      const skip = investments.skip_providers.filter((x) => x !== sym);
                      setInvestments({ skip_providers: e.target.checked ? [...skip, sym] : skip });
                    }}
                  />
                  I'll enter its prices
                </label>
              </div>
            );
          })}
        </fieldset>
      )}

      {!admin && (
        <Notice tone="note" className="mt-4">
          Only an admin can create accounts whose holdings are entered by hand. You can send one into an existing
          brokerage account whose holdings Purser tracks, leave it out, or ask an admin to run the import.
        </Notice>
      )}

      <Footer>
        <Button variant="outline" onClick={onBack}>
          Back
        </Button>
        <Button onClick={onNext} disabled={busy || missing.length > 0 || memberHeld}>
          Next: review
        </Button>
        {memberHeld && (
          <span className="text-xs text-warning">
            Only an admin can create an account for holdings: leave it out, choose an existing brokerage account, or
            ask an admin.
          </span>
        )}
        {!memberHeld && missing.length > 0 && (
          <span className="text-xs text-warning">
            Give {missing.length === 1 ? "the security" : `the ${missing.length} securities`} without a ticker a
            symbol, or leave {missing.length === 1 ? "its account" : "their accounts"} out, to go on.
          </span>
        )}
      </Footer>
    </div>
  );
}
