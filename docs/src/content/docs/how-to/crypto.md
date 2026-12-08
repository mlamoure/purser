---
title: Track cryptocurrency
description: Record coins such as bitcoin or ether as crypto holdings, to ten decimal places, and price them daily from Coinbase.
---

Coins are holdings like shares: you record what an account holds, and
Purser values it every day. Two things are different for a coin, and both
come from its **type**, **Crypto**:

- **Where its price comes from.** A crypto symbol is priced only from
  Coinbase, as its US dollar pair (`BTC-USD`), and is never sent to the
  stock providers. A stock or fund is never sent to Coinbase. This matters
  because `BTC` and `ETH` are also the tickers of exchange-traded funds: a
  coin recorded as `BTC` without the type would be valued at the fund's
  price.
- **Nothing else.** Quantities and prices take up to ten decimal places for
  every holding, so a balance such as `0.12345678` BTC fits.

Purser tracks the coins you enter (or import). It does not connect to an
exchange account or read a wallet address, and it prices US dollar pairs
only.

## Turn on crypto prices

**Settings -> Market data** has a section for each kind of holding:
**Stocks and funds**, and **Crypto**. In **Crypto**, set **Provider** to
**Coinbase**, then **Save**. The section then says: no key; Coinbase's
[Market Data Terms](https://www.coinbase.com/legal/market_data) apply and allow personal use. Purser asks Coinbase's public market data
for the daily US dollar price of each coin, by its ticker only. Once saved,
**Test crypto prices** asks for a few days of `BTC-USD`. The default is
**Off**: until you choose Coinbase, Purser asks no one for crypto prices,
and a crypto holding shows no price unless you enter one. Market data then
names the crypto symbols it is not pricing, and **Fetch now** says crypto
was not asked. The setting is also `PURSER_PRICE_CRYPTO_PROVIDER` and
`price_crypto_provider` on `PUT /config` (see
[Configuration](../../reference/configuration/)).

Your Purser calls Coinbase itself; nothing passes through anyone else.

## Record a coin

In the account's **Positions**, **+ position**: the symbol, **Type**
**Crypto** (the default is **Stock or fund**), and the quantity. When the
symbol is already crypto, the form says so and keeps it crypto. A crypto
holding is marked **crypto** wherever holdings are listed (the account's
positions and holdings, and the **Investments** page).

From an agent, record the holding with `kind="crypto"`:

```text
record_position(account="assets.exchange", symbol="BTC-USD",
                quantity="0.12345678", as_of="2026-10-14", kind="crypto")
```

Over REST, the same `kind` on the position you open:

```bash
curl -X POST https://purser.example.com/accounts/<id>/positions \
  -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"symbol": "BTC-USD", "quantity": "0.12345678", "as_of": "2026-10-14", "kind": "crypto"}'
```

The type belongs to the symbol, so it applies to every account that holds
it. The account is a brokerage account whose holdings are entered in Purser,
as for shares ([Enter holdings in Purser](../manual-holdings/)); buys, sells,
transfers out and re-counts work the same way.

## Name the symbol

Coinbase is asked for the symbol's pair, in this order:

1. The symbol's **Coinbase pair**, when you set one (symbol settings).
2. The symbol itself, when it is already a pair: `BTC-USD`, `ETH-USD`.
3. Otherwise the symbol with `-USD` added: `BAT` is asked as `BAT-USD`.

So record bitcoin as `BTC-USD` (or `BTC` typed crypto), and give a symbol
that is not a coin's ticker, such as `BITCOIN`, the Coinbase pair
`BTC-USD`. To hold both the `BTC` fund and bitcoin, record bitcoin as
`BTC-USD`: they are then two symbols. A pair quoted in another currency
(`ETH-EUR`) is refused.

## Make an existing holding crypto

A coin you already hold under some symbol (from an import, say) keeps its
history; only its type changes. In **Settings -> Market data -> Symbol
settings**, set the symbol's **Type** to **Crypto**, and its **Coinbase
pair** if the symbol is not a coin's ticker; left empty, the field shows the
pair Purser will ask for (`BAT` gives `BAT-USD`). Over REST:

```bash
curl -X PUT https://purser.example.com/prices/symbols/BITCOIN \
  -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"kind": "crypto", "aliases": {"coinbase": "BTC-USD"}}'
```

An agent calls `set_symbol_settings(symbol="BITCOIN", kind="crypto",
coinbase="BTC-USD")`. The next price run asks Coinbase for every date the
symbol was held. Prices a stock provider had stored under the symbol (a
ticker it knew, such as a fund's) are removed in the same change, so only
Coinbase's closes and the prices you entered value the coin; making a coin a
stock or fund again removes Coinbase's the same way.

## Decimal places

Quantities and prices hold up to ten decimal places. Bitcoin's eight fit
exactly. Ether is held to 18 places: enter the balance rounded to ten, which
is far below a cent of value. A figure with more than ten places is refused,
never rounded silently.

## Daily prices

The daily price job (06:40 UTC) and **Fetch now** fetch crypto prices the
same way as stock prices: every date your crypto holdings need that
Coinbase has not answered yet, from a week before each holding's first day.
A coin's close is the close of the UTC day, so every day of the week has
one, weekends included; the day still open is never stored. A first run for
a coin held for years asks for its history in pages of 300 days, with a
short pause between pages.

## A coin Coinbase does not list

Coinbase answers "not found" for a pair it does not list. The holding then
shows no price, like any symbol with no close, and you record its price by
hand:

```text
record_price(symbol="EXAMPLECOIN", date="2026-10-16", close="0.0412")
```

Or mark the symbol **Don't fetch prices for this symbol** so it is not asked
again, and keep entering its prices.
