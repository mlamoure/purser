import { useId, useState } from "react";
import { Link } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api, errorDetail } from "../../lib/api";
import { configQuery } from "../../lib/config";
import { useIsAdmin } from "../../lib/useIsAdmin";
import { useFormatTimestamp } from "../../lib/clock";
import { QueryState } from "../../components/QueryState";
import { Badge, Button, Card, CardTitle, ErrorText, Input, Label, Table, Td, Th } from "../../components/ui";
import { RowMenu } from "../../components/RowMenu";
import type { components } from "../../api/schema";
import {
  KINDS,
  defaultCoinbasePair,
  storedKind,
  symbolSettingsQuery,
  type Kind,
  type SymbolSetting,
} from "../../lib/symbols";
import { BENCHMARK_PRESETS, benchmarkLabel } from "../../lib/performance";
import { priceStatusQuery } from "../../lib/prices";
import { MIX_CLASSES, assetClassLabel, type AssetClass } from "../../lib/labels";
import { formatDate } from "../../lib/dates";

type ConfigOut = components["schemas"]["ConfigOut"];
type ConfigUpdate = components["schemas"]["ConfigUpdate"];
type FetchOut = components["schemas"]["FetchOut"];
type PriceTestOut = components["schemas"]["PriceTestOut"];
type Provider = NonNullable<ConfigUpdate["price_provider"]>;
type CryptoProvider = NonNullable<ConfigUpdate["price_crypto_provider"]>;

const selectClass = "h-9 w-full rounded-md border border-border bg-card px-2 text-sm";

/** POST /prices/test (#682): a key being entered, or the stored one when
 * the body is empty. The answer carries a status and a fixed reason only. */
async function testProvider(body: components["schemas"]["PriceTestIn"]): Promise<PriceTestOut> {
  const { data, error: err } = await api.POST("/prices/test", { body });
  if (err || !data) throw new Error(errorDetail(err));
  return data;
}

/** "the provider refused it (HTTP 401)" for a failed test. */
function testFailure(t: PriceTestOut) {
  return `${t.reason ?? "failed"}${t.status != null ? ` (HTTP ${t.status})` : ""}`;
}

/** What each provider covers, shown under the choice (#686). */
const PROVIDERS: { value: Provider; label: string; help: string }[] = [
  { value: "none", label: "None", help: "" },
  {
    value: "tiingo",
    label: "Tiingo (end-of-day)",
    help: "US stocks, ETFs and mutual funds. A free account and API key at tiingo.com.",
  },
  {
    value: "eodhd",
    label: "EODHD (end-of-day)",
    help:
      "Exchanges worldwide (e.g. VOD.LSE, SHOP.TO) and US mutual funds. A free key allows 20 requests a day and one year of history; a paid plan lifts both. London prices are in pence.",
  },
  {
    value: "twelvedata",
    label: "Twelve Data (end-of-day)",
    help:
      "US stocks, ETFs and mutual funds. A free key allows 8 requests a minute and 800 a day.",
  },
];

/** The provider's key field: write-only, so only whether one is set shows. */
function KeyField({
  id,
  label,
  isSet,
  value,
  onChange,
}: {
  id: string;
  label: string;
  isSet: boolean;
  value: string;
  onChange: (v: string) => void;
}) {
  return (
    <div className="space-y-1">
      <Label htmlFor={id}>
        {label}{" "}
        <Badge variant={isSet ? "green" : "default"}>{isSet ? "set" : "not set"}</Badge>
      </Label>
      <Input
        id={id}
        type="password"
        autoComplete="off"
        value={value}
        onChange={(e) => onChange(e.target.value)}
        placeholder={isSet ? "enter a new key to replace" : "key"}
      />
    </div>
  );
}

/** Each provider's condition of use, in its own words, with a link to its
 * own page (#1216, decision 240). Purser makes no promise of its own about a
 * licence: the line says what the provider's page says, and nothing more. */
const TERMS: Record<Exclude<Provider | CryptoProvider, "none">, { link: string; href: string; after: string; before?: string }> = {
  tiingo: {
    link: "Tiingo's pricing page",
    href: "https://www.tiingo.com/about/pricing",
    after: " says its free plan is for your own personal use only.",
  },
  eodhd: {
    link: "EODHD's terms",
    href: "https://eodhd.com/financial-apis/terms-conditions",
    after: " apply.",
  },
  twelvedata: {
    link: "Twelve Data's terms",
    href: "https://twelvedata.com/terms",
    after: " apply.",
  },
  coinbase: {
    before: "No key. ",
    link: "Coinbase's Market Data Terms",
    href: "https://www.coinbase.com/legal/market_data",
    after: " apply and allow personal use.",
  },
};

function Terms({ name }: { name: Provider | CryptoProvider }) {
  if (name === "none") return null;
  const t = TERMS[name];
  return (
    <p className="text-xs text-muted-foreground">
      {t.before}
      <a className="underline" href={t.href} target="_blank" rel="noreferrer">
        {t.link}
      </a>
      {t.after}
    </p>
  );
}

/** Test connection (#682): asks the provider with its saved key (Coinbase
 * takes none) and says what it answered. */
function useProviderTest() {
  const [error, setError] = useState<string | null>(null);
  const [tested, setTested] = useState<string | null>(null);
  const test = useMutation({
    mutationFn: (name: Exclude<Provider | CryptoProvider, "none">) => testProvider({ provider: name }),
    onSuccess: (t) => {
      setError(null);
      const answered =
        t.provider === "coinbase" ? "coinbase answered." : `${t.provider} answered with the saved key.`;
      setTested(t.ok ? `Connection OK: ${answered}` : null);
      if (!t.ok) setError(`Connection test failed: ${testFailure(t)}.`);
    },
    onError: (e) => {
      setTested(null);
      setError(e.message);
    },
  });
  return { test, tested, setTested, error, setError };
}

/** A settings card the page's tests and screen readers find by its title. */
function SectionCard({ heading, children }: { heading: string; children: React.ReactNode }) {
  const id = useId();
  return (
    <Card role="region" aria-labelledby={id}>
      <CardTitle id={id}>{heading}</CardTitle>
      {children}
    </Card>
  );
}

/** Stocks and funds (#1216): the daily-close provider, a fallback for what
 * it cannot answer (#686), and the staleness threshold (issue #390,
 * decision 89), which every holding shares. Keys are write-only: only their
 * presence is shown, and a new one is tested before it is saved (#682). */
function StocksCard({ initial }: { initial: ConfigOut }) {
  const qc = useQueryClient();
  const [provider, setProvider] = useState<Provider>(
    (initial.values.price_provider as Provider) ?? "none",
  );
  const [fallback, setFallback] = useState<Provider>(
    (initial.values.price_fallback_provider as Provider) ?? "none",
  );
  const [apiKey, setApiKey] = useState("");
  const [fallbackKey, setFallbackKey] = useState("");
  const [staleDays, setStaleDays] = useState(String(initial.values.price_stale_days));
  const { test, tested, setTested, error, setError } = useProviderTest();
  const save = useMutation({
    mutationFn: async (body: ConfigUpdate) => {
      // A new key is tested first: a refused key is never saved (#682).
      const checks: [Provider | null | undefined, string | null | undefined, string][] = [
        [body.price_provider, body.price_api_key, "The key"],
        [body.price_fallback_provider, body.price_fallback_api_key, "The fallback key"],
      ];
      for (const [name, key, what] of checks) {
        if (!key || !name || name === "none") continue;
        const t = await testProvider({ provider: name, api_key: key });
        if (!t.ok) throw new Error(`${what} was not saved: the test failed, ${testFailure(t)}.`);
      }
      const { error: err } = await api.PUT("/config", { body });
      if (err) throw new Error(errorDetail(err));
    },
    onSuccess: () => {
      setApiKey("");
      setFallbackKey("");
      qc.invalidateQueries({ queryKey: ["config"] });
      qc.invalidateQueries({ queryKey: ["price-status"] });
    },
    onError: (e) => setError(e.message),
  });
  const help = (name: Provider) => PROVIDERS.find((p) => p.value === name)?.help;
  const savedProvider = initial.values.price_provider as Provider;
  const savedFallback = (initial.values.price_fallback_provider ?? "none") as Provider;

  return (
    <SectionCard heading="Stocks and funds">
      <p className="mb-4 text-sm text-muted-foreground">
        The provider is asked for the daily closes of your stocks, ETFs and funds. It sees ticker
        symbols only, never share counts, accounts or values. If it doesn&apos;t carry a symbol, the
        fallback provider is asked.
      </p>
      <div className="grid grid-cols-1 gap-4 md:grid-cols-3">
        <div className="space-y-1">
          <Label htmlFor="price-provider">Provider</Label>
          <select
            id="price-provider"
            className={selectClass}
            value={provider}
            onChange={(e) => {
              const next = e.target.value as Provider;
              setProvider(next);
              if (next === fallback) setFallback("none");
            }}
          >
            {PROVIDERS.map((p) => (
              <option key={p.value} value={p.value}>
                {p.label}
              </option>
            ))}
          </select>
          {help(provider) && <p className="text-xs text-muted-foreground">{help(provider)}</p>}
          <Terms name={provider} />
        </div>
        {provider !== "none" && (
          <KeyField
            id="price-key"
            label="API key"
            isSet={initial.price_api_key_set && provider === savedProvider}
            value={apiKey}
            onChange={setApiKey}
          />
        )}
        <div className="space-y-1">
          <Label htmlFor="price-stale">Stale after (days)</Label>
          <Input
            id="price-stale"
            inputMode="numeric"
            value={staleDays}
            onChange={(e) => setStaleDays(e.target.value)}
          />
          <p className="text-xs text-muted-foreground">For every holding, coins included.</p>
        </div>
        {provider !== "none" && (
          <div className="space-y-1">
            <Label htmlFor="price-fallback">Fallback provider</Label>
            <select
              id="price-fallback"
              className={selectClass}
              value={fallback}
              onChange={(e) => setFallback(e.target.value as Provider)}
            >
              {PROVIDERS.filter((p) => p.value !== provider).map((p) => (
                <option key={p.value} value={p.value}>
                  {p.value === "none" ? "none" : p.label}
                </option>
              ))}
            </select>
            {fallback !== "none" && help(fallback) && (
              <p className="text-xs text-muted-foreground">{help(fallback)}</p>
            )}
            <Terms name={fallback} />
          </div>
        )}
        {provider !== "none" && fallback !== "none" && (
          <KeyField
            id="price-fallback-key"
            label="Fallback API key"
            isSet={!!initial.price_fallback_api_key_set && fallback === savedFallback}
            value={fallbackKey}
            onChange={setFallbackKey}
          />
        )}
      </div>
      <div className="mt-4 flex flex-wrap gap-2">
        <Button
          disabled={save.isPending}
          onClick={() => {
            setError(null);
            setTested(null);
            // Digits only, then Number: "7.5", "10abc", "1e2", "0x10" and "+7"
            // are refused, never read as 7, 10, 100, 16 and 7.
            const typed = staleDays.trim();
            const days = /^\d+$/.test(typed) ? Number(typed) : Number.NaN;
            if (!Number.isInteger(days) || days < 1 || days > 365) {
              setError("Stale after must be a whole number of days, 1 to 365.");
              return;
            }
            const chosenFallback = provider === "none" ? "none" : fallback;
            const body: ConfigUpdate = { price_provider: provider, price_stale_days: days };
            if (chosenFallback !== savedFallback) body.price_fallback_provider = chosenFallback;
            if (provider !== "none" && apiKey.trim()) body.price_api_key = apiKey.trim();
            if (chosenFallback !== "none" && fallbackKey.trim())
              body.price_fallback_api_key = fallbackKey.trim();
            save.mutate(body);
          }}
        >
          {save.isPending ? "Saving…" : "Save"}
        </Button>
        {savedProvider !== "none" && initial.price_api_key_set && (
          <Button variant="outline" disabled={test.isPending} onClick={() => test.mutate(savedProvider)}>
            {test.isPending ? "Testing…" : "Test connection"}
          </Button>
        )}
        {savedFallback !== "none" && initial.price_fallback_api_key_set && (
          <Button variant="outline" disabled={test.isPending} onClick={() => test.mutate(savedFallback)}>
            Test fallback
          </Button>
        )}
      </div>
      {save.isSuccess && <p className="mt-2 text-sm text-success">Saved.</p>}
      {tested && (
        <p className="mt-2 text-sm text-success" role="status">
          {tested}
        </p>
      )}
      <ErrorText>{error}</ErrorText>
    </SectionCard>
  );
}

/** Crypto (#1211, #1216): the provider of the daily closes of the symbols
 * typed crypto, off by default. Coinbase takes no key, so its choice is
 * saved as it is and tested with its saved setting. */
function CryptoCard({ initial }: { initial: ConfigOut }) {
  const qc = useQueryClient();
  const savedCrypto = (initial.values.price_crypto_provider ?? "none") as CryptoProvider;
  const [crypto, setCrypto] = useState<CryptoProvider>(savedCrypto);
  const { test, tested, setTested, error, setError } = useProviderTest();
  const save = useMutation({
    mutationFn: async (body: ConfigUpdate) => {
      const { error: err } = await api.PUT("/config", { body });
      if (err) throw new Error(errorDetail(err));
    },
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["config"] });
      qc.invalidateQueries({ queryKey: ["price-status"] });
    },
    onError: (e) => setError(e.message),
  });

  return (
    <SectionCard heading="Crypto">
      <p className="mb-4 text-sm text-muted-foreground">
        The provider is asked for the daily US dollar price of each coin you hold, by its ticker
        only. Only symbols typed crypto are sent to it, and never to the stocks and funds provider.
      </p>
      <div className="grid grid-cols-1 gap-4 md:grid-cols-3">
        <div className="space-y-1">
          <Label htmlFor="price-crypto">Provider</Label>
          <select
            id="price-crypto"
            className={selectClass}
            value={crypto}
            onChange={(e) => setCrypto(e.target.value as CryptoProvider)}
          >
            <option value="none">Off</option>
            <option value="coinbase">Coinbase</option>
          </select>
          <Terms name={crypto} />
        </div>
      </div>
      <div className="mt-4 flex flex-wrap gap-2">
        <Button
          disabled={save.isPending || crypto === savedCrypto}
          onClick={() => {
            setError(null);
            setTested(null);
            save.mutate({ price_crypto_provider: crypto });
          }}
        >
          {save.isPending ? "Saving…" : "Save"}
        </Button>
        {savedCrypto !== "none" && (
          <Button variant="outline" disabled={test.isPending} onClick={() => test.mutate(savedCrypto)}>
            {test.isPending ? "Testing…" : "Test crypto prices"}
          </Button>
        )}
      </div>
      {save.isSuccess && <p className="mt-2 text-sm text-success">Saved.</p>}
      {tested && (
        <p className="mt-2 text-sm text-success" role="status">
          {tested}
        </p>
      )}
      <ErrorText>{error}</ErrorText>
    </SectionCard>
  );
}

/** At most this many benchmarks (the server's limit, PUT /config). */
const MAX_BENCHMARKS = 5;

/** Benchmarks (#1344, decision 345): the symbols investment performance is
 * compared with, the first the default line. Saved through PUT /config
 * `price_benchmarks`; the daily price job fetches them. A preset is added
 * with one click, any other symbol by typing it. */
function BenchmarksCard({ initial }: { initial: ConfigOut }) {
  const qc = useQueryClient();
  const saved = initial.values.price_benchmarks ?? [];
  const [list, setList] = useState<string[]>(saved);
  const [typed, setTyped] = useState("");
  const [error, setError] = useState<string | null>(null);
  const save = useMutation({
    mutationFn: async (price_benchmarks: string[]) => {
      const { error: err } = await api.PUT("/config", { body: { price_benchmarks } });
      if (err) throw new Error(errorDetail(err));
    },
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["config"] });
      qc.invalidateQueries({ queryKey: ["price-status"] });
      qc.invalidateQueries({ queryKey: ["investment-performance"] });
    },
    onError: (e) => setError(e.message),
  });
  const add = (symbol: string) => {
    const s = symbol.trim().toUpperCase();
    if (!s || list.includes(s) || list.length >= MAX_BENCHMARKS) return;
    setList([...list, s]);
    setTyped("");
  };
  const changed = list.join(",") !== saved.join(",");
  const presets = BENCHMARK_PRESETS.filter((p) => !list.includes(p.symbol));
  return (
    <SectionCard heading="Benchmarks">
      <p className="mb-4 text-sm text-muted-foreground">
        Investment performance is compared with these, given the same deposits. The first is the default.
      </p>
      {list.length === 0 ? (
        <p className="mb-3 text-sm text-muted-foreground">No benchmark: performance is compared with nothing.</p>
      ) : (
        <ol aria-label="Benchmarks" className="mb-3 flex flex-wrap gap-2">
          {list.map((symbol, i) => (
            <li key={symbol} className="inline-flex items-center gap-1.5 rounded-md border border-border py-1 pl-2.5 pr-1 text-sm">
              {benchmarkLabel(symbol)}
              {i === 0 ? <Badge>default</Badge> : (
                <Button size="sm" variant="ghost" className="h-6 px-1.5 text-xs" aria-label={`Make ${symbol} the default`}
                  onClick={() => setList([symbol, ...list.filter((s) => s !== symbol)])}>
                  Make default
                </Button>
              )}
              <Button size="sm" variant="ghost" className="h-6 px-1.5 text-xs" aria-label={`Remove ${symbol}`}
                onClick={() => setList(list.filter((s) => s !== symbol))}>
                Remove
              </Button>
            </li>
          ))}
        </ol>
      )}
      {list.length < MAX_BENCHMARKS && (
        <div className="flex flex-wrap items-end gap-2">
          {presets.map((p) => (
            <Button key={p.symbol} size="sm" variant="outline" onClick={() => add(p.symbol)}>
              + {p.name} ({p.symbol})
            </Button>
          ))}
          <form className="flex items-end gap-2" onSubmit={(e) => { e.preventDefault(); add(typed); }}>
            <div className="space-y-1">
              <Label htmlFor="benchmark-symbol">Another symbol</Label>
              <Input id="benchmark-symbol" value={typed} onChange={(e) => setTyped(e.target.value)} placeholder="GSPC.INDX" className="w-36" />
            </div>
            <Button type="submit" size="sm" variant="outline" disabled={!typed.trim()}>Add</Button>
          </form>
        </div>
      )}
      <div className="mt-4 flex flex-wrap gap-2">
        <Button disabled={save.isPending || !changed} onClick={() => { setError(null); save.mutate(list); }}>
          {save.isPending ? "Saving…" : "Save"}
        </Button>
      </div>
      {save.isSuccess && !changed && <p className="mt-2 text-sm text-success">Saved.</p>}
      <ErrorText>{error}</ErrorText>
    </SectionCard>
  );
}

/** The class ETFs of "Your target mix" (#1347, decision 374): the fund each
 * asset class is measured by when a scope is compared with its target mix.
 * Saved whole through PUT /config `price_class_benchmarks`, an empty field
 * leaving its class without one; Restore defaults is DELETE
 * /config/price_class_benchmarks. The daily price job fetches the ETFs of the
 * classes a target weights. */
function ClassBenchmarksCard({ initial }: { initial: ConfigOut }) {
  const qc = useQueryClient();
  const fields = (map: Record<string, string> | undefined) =>
    Object.fromEntries(MIX_CLASSES.map((cls) => [cls, map?.[cls] ?? ""])) as Record<AssetClass, string>;
  const saved = fields(initial.values.price_class_benchmarks);
  const [etfs, setEtfs] = useState(saved);
  const [error, setError] = useState<string | null>(null);
  const done = (data: ConfigOut | undefined) => {
    setError(null);
    if (data) {
      qc.setQueryData(configQuery.queryKey, data);
      setEtfs(fields(data.values.price_class_benchmarks));
    }
    qc.invalidateQueries({ queryKey: ["config"] });
    qc.invalidateQueries({ queryKey: ["price-status"] });
    qc.invalidateQueries({ queryKey: ["investment-performance"] });
  };
  const save = useMutation({
    mutationFn: async (price_class_benchmarks: Record<string, string>) => {
      const { data, error: err } = await api.PUT("/config", { body: { price_class_benchmarks } });
      if (err) throw new Error(errorDetail(err));
      return data;
    },
    onSuccess: done,
    onError: (e) => setError(e.message),
  });
  const restore = useMutation({
    mutationFn: async () => {
      const { data, error: err } = await api.DELETE("/config/{key}", { params: { path: { key: "price_class_benchmarks" } } });
      if (err) throw new Error(errorDetail(err));
      return data;
    },
    onSuccess: done,
    onError: (e) => setError(e.message),
  });
  const changed = MIX_CLASSES.some((cls) => etfs[cls].trim().toUpperCase() !== saved[cls]);
  return (
    <SectionCard heading="Class ETFs">
      <p className="mb-4 text-sm text-muted-foreground">
        Your target mix compares a scope with one fund per asset class, weighted by the scope&apos;s target. A class
        left empty has no fund, so a target that gives it a share cannot be compared.
      </p>
      <div className="grid gap-x-4 gap-y-2 sm:grid-cols-2">
        {MIX_CLASSES.map((cls) => (
          <div key={cls} className="flex items-center justify-between gap-3">
            <Label htmlFor={`class-etf-${cls}`}>{assetClassLabel(cls)}</Label>
            <Input id={`class-etf-${cls}`} value={etfs[cls]} className="w-32 font-mono"
              onChange={(e) => setEtfs({ ...etfs, [cls]: e.target.value })} />
          </div>
        ))}
      </div>
      <div className="mt-4 flex flex-wrap gap-2">
        <Button disabled={save.isPending || !changed}
          onClick={() => save.mutate(Object.fromEntries(MIX_CLASSES.map((cls) => [cls, etfs[cls].trim().toUpperCase()])))}>
          {save.isPending ? "Saving…" : "Save"}
        </Button>
        <Button variant="outline" disabled={restore.isPending} onClick={() => restore.mutate()}>
          Restore defaults
        </Button>
      </div>
      {save.isSuccess && !changed && <p className="mt-2 text-sm text-success">Saved.</p>}
      <ErrorText>{error}</ErrorText>
    </SectionCard>
  );
}

type ClassBenchmark = components["schemas"]["ClassBenchmarkPriceOut"];

/** Each class ETF with its newest close, and whether a target weights its
 * class (the price job fetches it then): GET /prices/status, every session. */
function ClassBenchmarkList({ rows }: { rows: ClassBenchmark[] }) {
  if (rows.length === 0) return null;
  return (
    <div className="mt-3 text-sm text-muted-foreground">
      <p>Class ETFs of Your target mix:</p>
      <ul aria-label="Class ETFs" className="mt-1 space-y-0.5">
        {rows.map((r) => (
          <li key={r.class}>
            {assetClassLabel(r.class)}: <span className="font-mono">{r.symbol}</span>,{" "}
            {r.price_as_of ? `latest close ${formatDate(r.price_as_of)}` : "no close yet"}
            {r.price_only && " (price only)"}
            {r.in_use && " · in a target"}
          </li>
        ))}
      </ul>
    </div>
  );
}

function StatusCard({ canFetch }: { canFetch: boolean }) {
  const qc = useQueryClient();
  const [result, setResult] = useState<FetchOut | null>(null);
  const [error, setError] = useState<string | null>(null);
  const status = useQuery(priceStatusQuery);
  const fetchNow = useMutation({
    mutationFn: async () => {
      const { data, error: err } = await api.POST("/prices/fetch");
      if (err) throw new Error(errorDetail(err));
      return data;
    },
    onSuccess: (data) => {
      setResult(data ?? null);
      setError(null);
      qc.invalidateQueries({ queryKey: ["price-status"] });
      qc.invalidateQueries({ queryKey: ["positions"] });
    },
    onError: (e) => setError(e.message),
  });
  const s = status.data;
  const formatTimestamp = useFormatTimestamp();

  return (
    <Card>
      <div className="mb-4 flex items-center justify-between gap-4">
        <CardTitle className="mb-0">Last run</CardTitle>
        {canFetch && (
          <Button size="sm" variant="outline" disabled={fetchNow.isPending} onClick={() => fetchNow.mutate()}>
            {fetchNow.isPending ? "Fetching…" : "Fetch now"}
          </Button>
        )}
      </div>
      {s && (
        <div className="space-y-1 text-sm text-muted-foreground">
          <p>
            Last run: {s.last_run_at ? formatTimestamp(s.last_run_at) : "never"}.
            {s.next_run_at && <> Next run: {formatTimestamp(s.next_run_at)}.</>}
          </p>
          <p>
            Latest price fetched:{" "}
            {s.last_fetched_at ? formatTimestamp(s.last_fetched_at) : "none yet"}.
          </p>
          {s.last_failure && (
            <p className="text-destructive">
              Last failure: {s.last_failure.symbol ?? "?"}
              {failureDetail(s.last_failure.status, s.last_failure.reason)} on{" "}
              {formatTimestamp(s.last_failure.at)}.
            </p>
          )}
        </div>
      )}
      {result && (
        <p className="mt-2 text-sm" role="status">
          {fetchHeadline(result)}
          {result.failed.length > 0 &&
            ` ${result.failed.length} symbol(s) failed: ${result.failed
              .map((f) => `${f.symbol}${failureDetail(f.status, f.reason)}`)
              .join(", ")}.`}{" "}
          Re-valued {result.accounts_projected} account(s).
        </p>
      )}
      {s && <SymbolSummary symbols={s.symbols} />}
      {s && <ClassBenchmarkList rows={s.class_benchmarks ?? []} />}
      {s && <CryptoOff cryptoProvider={s.crypto_provider} symbols={s.symbols} />}
      <QueryState query={status} what="the price status" />
      <ErrorText>{error}</ErrorText>
    </Card>
  );
}


type SymbolPrice = components["schemas"]["SymbolPriceOut"];

/** The symbols Purser prices, in one line (#684): how many, and which are
 * stale or have no price. Each holding, with its price and where it came
 * from, is on the Investments page. */
function SymbolSummary({ symbols }: { symbols: SymbolPrice[] }) {
  if (symbols.length === 0) {
    return <p className="mt-2 text-sm text-muted-foreground">Purser prices no symbol today.</p>;
  }
  const noPrice = symbols.filter((r) => r.close == null).map((r) => r.symbol);
  const stale = symbols.filter((r) => r.stale && r.close != null).map((r) => r.symbol);
  return (
    <p className="mt-2 text-sm text-muted-foreground" role="note">
      Purser prices {symbols.length} symbol{symbols.length === 1 ? "" : "s"}
      {stale.length === 0 && noPrice.length === 0 && ", all current"}.
      {stale.length > 0 && <> Stale: <span className="font-mono">{stale.join(", ")}</span>.</>}
      {noPrice.length > 0 && <> No price: <span className="font-mono">{noPrice.join(", ")}</span>.</>}{" "}
      Each holding and where its price comes from is on the{" "}
      <Link to="/investments" className="underline">
        Investments
      </Link>{" "}
      page.
    </p>
  );
}

/** What Fetch now did. `skipped` says why the stock provider was not asked
 * and `crypto_skipped` why the crypto symbols were not (#1211): either can be
 * set while the other provider fetched closes. */
function fetchHeadline(result: FetchOut): string {
  const reasons = [result.skipped, result.crypto_skipped].filter(Boolean).join("; ");
  if (reasons && result.fetched === 0) return `Nothing fetched: ${reasons}.`;
  const fetched = `Fetched ${result.fetched} close(s) for ${result.symbols} symbol(s).`;
  return reasons ? `${fetched} Not asked: ${reasons}.` : fetched;
}

/** Why crypto symbols have no price while crypto prices are off (#1211),
 * shown to every session: the provider choice itself is admin-only. */
function CryptoOff({ cryptoProvider, symbols }: { cryptoProvider: string; symbols: SymbolPrice[] }) {
  const coins = symbols.filter((r) => r.kind === "crypto").map((r) => r.symbol);
  if (cryptoProvider !== "none" || coins.length === 0) return null;
  return (
    <p className="mt-2 text-sm text-muted-foreground" role="note">
      Crypto prices are off, so Purser fetches no price for{" "}
      <span className="font-mono">{coins.join(", ")}</span>. Choose a provider under Crypto, or enter
      their prices by hand.
    </p>
  );
}

/** " (HTTP 404, not found)": the status and the reason a fetch failed. */
function failureDetail(status: number | null | undefined, reason: string | null | undefined) {
  const parts = [status != null ? `HTTP ${status}` : null, reason ?? null].filter(Boolean);
  return parts.length ? ` (${parts.join(", ")})` : "";
}
/** What this page prices (#678, #689), in one sentence. Shown to every
 * session, above the admin-only provider card. */
function Scope() {
  return (
    <p className="text-sm text-muted-foreground" role="note">
      Market data prices the holdings of every account that isn&apos;t connected through SimpleFIN.
      SimpleFIN accounts are valued by your bank.
    </p>
  );
}

/** Per-symbol price settings (#686): the symbol's ticker at each provider
 * (a London listing at EODHD is VOD.LSE, say), its type (#1211: a crypto
 * symbol is priced from Coinbase, as its Coinbase pair, and takes no Tiingo
 * or EODHD ticker), and symbols never sent to a provider, whose prices are
 * entered by hand (a plan-only fund). Write scope. */
function SymbolSettingsCard() {
  const qc = useQueryClient();
  const settings = useQuery(symbolSettingsQuery);
  const [symbol, setSymbol] = useState("");
  const [tiingo, setTiingo] = useState("");
  const [eodhd, setEodhd] = useState("");
  const [coinbase, setCoinbase] = useState("");
  // null until chosen: the typed symbol's stored type shows, and the save
  // leaves the type as it is (the server keeps it when `kind` is omitted).
  const [chosenKind, setChosenKind] = useState<Kind | null>(null);
  const [skip, setSkip] = useState(false);
  const [dropFetched, setDropFetched] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [dropped, setDropped] = useState<string | null>(null);
  const refresh = () => {
    qc.invalidateQueries({ queryKey: ["price-symbols"] });
    qc.invalidateQueries({ queryKey: ["price-status"] });
  };
  const done = () => {
    setError(null);
    refresh();
  };
  const save = useMutation({
    mutationFn: async () => {
      const path = { symbol: symbol.trim() };
      const { error: err } = await api.PUT("/prices/symbols/{symbol}", {
        params: { path },
        body: {
          skip_providers: skip,
          aliases: { tiingo: tiingo.trim(), eodhd: eodhd.trim(), coinbase: coinbase.trim() },
          ...(chosenKind ? { kind: chosenKind } : {}),
        },
      });
      if (err) throw new Error(errorDetail(err));
      if (!(skip && dropFetched)) return null;
      // The closes a provider stored for it, say a listed security's that
      // shares the ticker (#1017); its own closes stay.
      const drop = await api.DELETE("/prices/symbols/{symbol}/provider-closes", {
        params: { path },
      });
      if (drop.error || !drop.data) throw new Error(errorDetail(drop.error));
      return drop.data;
    },
    onSuccess: (drop) => {
      setSymbol("");
      setTiingo("");
      setEodhd("");
      setCoinbase("");
      setChosenKind(null);
      setSkip(false);
      setDropFetched(false);
      setDropped(
        drop ? `Removed ${drop.dropped} fetched ${drop.dropped === 1 ? "price" : "prices"} of ${drop.symbol}.` : null,
      );
      done();
    },
    onError: (e) => {
      // The setting may be saved though removing the fetched prices failed.
      refresh();
      setError(e.message);
    },
  });
  const remove = useMutation({
    mutationFn: async (target: string) => {
      const { error: err } = await api.DELETE("/prices/symbols/{symbol}", {
        params: { path: { symbol: target } },
      });
      if (err) throw new Error(errorDetail(err));
    },
    onSuccess: done,
    onError: (e) => setError(e.message),
  });
  const edit = (row: SymbolSetting) => {
    setSymbol(row.symbol);
    setTiingo(row.aliases.tiingo ?? "");
    setEodhd(row.aliases.eodhd ?? "");
    setCoinbase(row.aliases.coinbase ?? "");
    setChosenKind(row.kind);
    setSkip(row.skip_providers);
    setDropFetched(false);
  };
  const kind = chosenKind ?? storedKind(symbol, settings.data);
  const pairHelp = useId();

  return (
    <Card>
      <CardTitle>Symbol settings</CardTitle>
      <p className="mb-4 text-sm text-muted-foreground">
        Use this when a provider spells a ticker differently (EODHD lists Vodafone in London as{" "}
        <span className="font-mono">VOD.LSE</span>), to make a symbol crypto, or to stop Purser
        asking providers for a symbol none of them carry. Changing a ticker or the type asks the
        provider again.
      </p>
      {settings.data && settings.data.length > 0 && (
        <Table className="mb-4">
          <thead>
            <tr>
              <Th>Symbol</Th>
              <Th>Tiingo ticker</Th>
              <Th>EODHD ticker</Th>
              <Th>Coinbase pair</Th>
              <Th>Fetched</Th>
              <Th />
            </tr>
          </thead>
          <tbody>
            {settings.data.map((row) => (
              <tr key={row.symbol}>
                <Td>
                  <span className="font-mono">{row.symbol}</span>
                  {row.kind === "crypto" && <Badge className="ml-2">crypto</Badge>}
                </Td>
                <Td className="font-mono">{row.aliases.tiingo ?? "—"}</Td>
                <Td className="font-mono">{row.aliases.eodhd ?? "—"}</Td>
                <Td className="font-mono">
                  {row.kind === "crypto" ? (row.aliases.coinbase ?? defaultCoinbasePair(row.symbol)) : "—"}
                </Td>
                <Td>{row.skip_providers ? "no" : "yes"}</Td>
                <Td className="text-right">
                  {/* The row's own actions in one ⋯ menu (#1498, decision 418). */}
                  <RowMenu
                    name={row.symbol}
                    actions={[
                      { key: "edit", label: "Edit", onSelect: () => edit(row) },
                      {
                        key: "remove",
                        label: "Remove",
                        destructive: true,
                        disabled: remove.isPending,
                        onSelect: () => remove.mutate(row.symbol),
                      },
                    ]}
                  />
                </Td>
              </tr>
            ))}
          </tbody>
        </Table>
      )}
      <div className="grid grid-cols-1 gap-4 md:grid-cols-3 lg:grid-cols-5">
        <div className="space-y-1">
          <Label htmlFor="sym-symbol">Symbol</Label>
          <Input id="sym-symbol" value={symbol} onChange={(e) => setSymbol(e.target.value)} placeholder="VOD" />
        </div>
        <div className="space-y-1">
          <Label htmlFor="sym-kind">Type</Label>
          <select
            id="sym-kind"
            className={selectClass}
            value={kind}
            onChange={(e) => setChosenKind(e.target.value as Kind)}
          >
            {KINDS.map((k) => (
              <option key={k.value} value={k.value}>
                {k.label}
              </option>
            ))}
          </select>
        </div>
        {kind === "crypto" ? (
          <div className="space-y-1">
            <Label htmlFor="sym-coinbase">Coinbase pair</Label>
            <Input
              id="sym-coinbase"
              value={coinbase}
              onChange={(e) => setCoinbase(e.target.value)}
              placeholder={defaultCoinbasePair(symbol) || "e.g. BTC-USD"}
              aria-describedby={pairHelp}
            />
            <p id={pairHelp} className="text-xs text-muted-foreground">
              {symbol.trim()
                ? `Left empty, Purser asks for ${defaultCoinbasePair(symbol)}.`
                : "A US dollar pair. Left empty, the symbol is asked as its own pair."}
            </p>
          </div>
        ) : (
          <>
            <div className="space-y-1">
              <Label htmlFor="sym-tiingo">Tiingo ticker</Label>
              <Input id="sym-tiingo" value={tiingo} onChange={(e) => setTiingo(e.target.value)} placeholder="its own spelling" />
            </div>
            <div className="space-y-1">
              <Label htmlFor="sym-eodhd">EODHD ticker</Label>
              <Input id="sym-eodhd" value={eodhd} onChange={(e) => setEodhd(e.target.value)} placeholder="e.g. VOD.LSE" />
            </div>
          </>
        )}
        <label className="flex items-end gap-2 pb-2 text-sm">
          <input type="checkbox" checked={skip} onChange={(e) => setSkip(e.target.checked)} />
          <span>
            Don&apos;t fetch prices for this symbol
            <span className="block text-xs text-muted-foreground">You&apos;ll enter its prices yourself.</span>
          </span>
        </label>
      </div>
      {skip && (
        <label className="mt-3 flex items-center gap-2 text-sm">
          <input type="checkbox" checked={dropFetched} onChange={(e) => setDropFetched(e.target.checked)} />
          <span>Also remove the prices already fetched for it (the ones you entered stay)</span>
        </label>
      )}
      <Button className="mt-4" disabled={save.isPending || !symbol.trim()} onClick={() => save.mutate()}>
        Save symbol
      </Button>
      {dropped && <p className="mt-2 text-sm text-muted-foreground">{dropped}</p>}
      <QueryState query={settings} what="the symbol settings" />
      <ErrorText>{error}</ErrorText>
    </Card>
  );
}

/** Settings -> Market data (#678; Prices before). The provider (GET/PUT /config) and Fetch now
 * (POST /prices/fetch) are admin-scoped; a member session sees the price
 * status (read scope) only, and never reads the config (#542). */
export default function MarketData() {
  const isAdmin = useIsAdmin();
  return (
    <div className="space-y-6">
      <Scope />
      {isAdmin && <Provider />}
      <StatusCard canFetch={isAdmin} />
      <SymbolSettingsCard />
    </div>
  );
}

function Provider() {
  const config = useQuery(configQuery);
  if (!config.data) return <QueryState query={config} what="settings" />;
  return (
    <>
      <StocksCard initial={config.data} />
      <CryptoCard initial={config.data} />
      <BenchmarksCard initial={config.data} />
      <ClassBenchmarksCard initial={config.data} />
    </>
  );
}
