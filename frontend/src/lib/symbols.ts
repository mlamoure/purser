/* A symbol's type and price settings (#686, #1211), shared by Settings ->
 * Market data and the add-position form. */
import { api, errorDetail } from "./api";
import type { components } from "../api/schema";

export type SymbolSetting = components["schemas"]["SymbolSettingOut"];
export type Kind = SymbolSetting["kind"];

/** The Type choice's options, in the words the docs use. */
export const KINDS: { value: Kind; label: string }[] = [
  { value: "security", label: "Stock or fund" },
  { value: "crypto", label: "Crypto" },
];

/** GET /prices/symbols (read scope): every symbol with its own settings. A
 * crypto symbol always has one, since its type lives there. */
export const symbolSettingsQuery = {
  queryKey: ["price-symbols"],
  queryFn: async (): Promise<SymbolSetting[]> => {
    const { data, error: err } = await api.GET("/prices/symbols");
    if (err || !data) throw new Error(errorDetail(err));
    return data;
  },
};

/** Whether a held symbol reads as a ticker once upper-cased (the server's
 * SYMBOL_PATTERN), rather than a description a feed sent for a fund with
 * none ("Example Target Retirement 2050 Trust"). Display only: a ticker is
 * set in monospace, a description in the page's font. */
export const isTicker = (symbol: string) => /^[A-Z0-9][A-Z0-9.-]{0,14}$/.test(symbol.trim().toUpperCase());

/** The symbol as Purser stores it: trimmed and upper-cased. */
export const symbolKey = (raw: string) => raw.trim().toUpperCase();

/** The stored type of a symbol as typed, from the settings list; a symbol
 * with no settings is a stock or fund. */
export function storedKind(raw: string, settings: SymbolSetting[] | undefined): Kind {
  const key = symbolKey(raw);
  return settings?.find((s) => s.symbol === key)?.kind ?? "security";
}

/** The Coinbase pair asked for a crypto symbol with no Coinbase pair of its
 * own (decision 239): the symbol itself when it is already a pair
 * (`BTC-USD`), else the symbol with `-USD` (`BAT` -> `BAT-USD`). Display only:
 * the server checks the pair when it is saved. */
export function defaultCoinbasePair(raw: string): string {
  const key = symbolKey(raw);
  if (!key) return "";
  return key.includes("-") ? key : `${key}-USD`;
}
