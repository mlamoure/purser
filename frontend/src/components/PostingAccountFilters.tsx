import { useQuery } from "@tanstack/react-query";
import { ListFilter } from "lucide-react";
import { accountTypeLabel, ACCOUNT_GROUPS } from "../lib/labels";
import { accountNamesQuery } from "../lib/names";
import type { PostingAccounts } from "../lib/postingAccounts";
import { Popover, PopoverContent, PopoverTrigger } from "./Popover";
import { QueryState } from "./QueryState";
import { Button } from "./ui";

type Option = { value: string; label: string };

const typeOptions = ACCOUNT_GROUPS.flatMap(({ types }) => [...types]).map((type) => ({
  value: type,
  label: accountTypeLabel(type),
}));

function toggle(values: string[], value: string, checked: boolean): string[] {
  return checked ? [...values, value] : values.filter((item) => item !== value);
}

function Choices({
  label,
  options,
  include,
  exclude,
  onInclude,
  onExclude,
}: {
  label: string;
  options: Option[];
  include: string[] | undefined;
  exclude: string[];
  onInclude: (values: string[] | undefined) => void;
  onExclude: (values: string[]) => void;
}) {
  return (
    <fieldset className="space-y-2">
      <legend className="font-semibold">{label}</legend>
      <label className="flex items-center gap-2">
        <input type="checkbox" checked={include !== undefined} onChange={(e) => onInclude(e.target.checked ? [] : undefined)} />
        Limit to selected {label.toLowerCase()}
      </label>
      {options.length > 0 && (
        <table className="w-full text-left">
          <thead className="text-xs text-muted-foreground">
            <tr>
              <th><span className="sr-only">Name</span></th>
              <th scope="col" className="w-14 text-center">Include</th>
              <th scope="col" className="w-14 text-center">Exclude</th>
            </tr>
          </thead>
          <tbody>
            {options.map(({ value, label: name }) => (
              <tr key={value} className="border-t border-border/60">
                <th scope="row" className="py-1.5 pr-2 font-normal">{name}</th>
                <td className="text-center">
                  <input
                    type="checkbox"
                    aria-label={`Include ${name}`}
                    disabled={include === undefined}
                    checked={include?.includes(value) ?? false}
                    onChange={(e) => onInclude(toggle(include ?? [], value, e.target.checked))}
                  />
                </td>
                <td className="text-center">
                  <input
                    type="checkbox"
                    aria-label={`Exclude ${name}`}
                    checked={exclude.includes(value)}
                    onChange={(e) => onExclude(toggle(exclude, value, e.target.checked))}
                  />
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </fieldset>
  );
}

function FilterFields({ filters, onChange }: { filters: PostingAccounts; onChange: (filters: PostingAccounts) => void }) {
  const accounts = useQuery(accountNamesQuery);
  return (
    <>
      <p className="text-xs text-muted-foreground">An account must match each inclusion filter. Exclusions take priority.</p>
      <Choices
        label="Account types"
        options={typeOptions}
        include={filters.include_account_types}
        exclude={filters.exclude_account_types ?? []}
        onInclude={(values) => onChange({ ...filters, include_account_types: values })}
        onExclude={(values) => onChange({ ...filters, exclude_account_types: values.length ? values : undefined })}
      />
      <QueryState query={accounts} what="accounts">
        {(rows) => (
          <Choices
            label="Accounts"
            options={rows.filter((a) => !a.is_virtual).map((a) => ({
              value: a.id,
              label: a.closed_at ? `${a.name} (closed)` : a.name,
            }))}
            include={filters.include_accounts}
            exclude={filters.exclude_accounts ?? []}
            onInclude={(values) => onChange({ ...filters, include_accounts: values })}
            onExclude={(values) => onChange({ ...filters, exclude_accounts: values.length ? values : undefined })}
          />
        )}
      </QueryState>
    </>
  );
}

export function PostingAccountFilters({ filters, onChange }: { filters: PostingAccounts; onChange: (filters: PostingAccounts) => void }) {
  const active = Object.keys(filters).length > 0;
  return (
    <Popover>
      <PopoverTrigger asChild>
        <Button type="button" variant="outline" size="sm">
          <ListFilter aria-hidden="true" className="size-4" />
          {active ? "Account filters active" : "Account filters"}
        </Button>
      </PopoverTrigger>
      <PopoverContent aria-label="Account filters" className="max-h-[min(70vh,38rem)] w-[min(22rem,calc(100vw-1rem))] space-y-4 overflow-auto p-4">
        <div className="flex items-center justify-between gap-2">
          <h2 className="font-semibold">Account filters</h2>
          {active && <Button type="button" variant="ghost" size="sm" onClick={() => onChange({})}>Reset filters</Button>}
        </div>
        <FilterFields filters={filters} onChange={onChange} />
      </PopoverContent>
    </Popover>
  );
}
