const postingAccountKeys = [
  "include_accounts",
  "exclude_accounts",
  "include_account_types",
  "exclude_account_types",
] as const;

type PostingAccountKey = (typeof postingAccountKeys)[number];
export type PostingAccounts = Partial<Record<PostingAccountKey, string[]>>;

export function readPostingAccounts(params: URLSearchParams): PostingAccounts {
  const filters: PostingAccounts = {};
  for (const key of postingAccountKeys) {
    if (params.has(key)) {
      const values = params.getAll(key);
      filters[key] = values.length === 1 && values[0] === "" ? [] : values;
    }
  }
  return filters;
}

/** REST uses repeated parameters and reserves a single blank for an empty inclusion. */
export function postingAccountsQuery(filters: PostingAccounts): PostingAccounts {
  const query: PostingAccounts = {};
  for (const key of postingAccountKeys) {
    const values = filters[key];
    if (values !== undefined) query[key] = values.length ? values : [""];
  }
  return query;
}

export function writePostingAccounts(params: URLSearchParams, filters: PostingAccounts): void {
  const query = postingAccountsQuery(filters);
  for (const key of postingAccountKeys) {
    params.delete(key);
    for (const value of query[key] ?? []) params.append(key, value);
  }
}
