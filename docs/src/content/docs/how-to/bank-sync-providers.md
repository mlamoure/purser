---
title: Bank sync providers
description: What a bank sync provider is, which ones Purser supports, and how to keep your accounts current without one.
---

Purser does not sign in to your bank. To bring in balances and transactions
automatically it uses a **bank sync provider**: a separate service that holds
the connection to your banks and hands Purser the data. You open an account
with the provider, connect your banks there, and give Purser a way to fetch
from it.

Bank sync is optional, but recommended: with it your accounts stay current
without any typing. A provider is a separate service with its own fees and its
own list of banks, so check that it covers yours before you rely on it.

## Supported providers

| Provider | Status | Set it up |
| --- | --- | --- |
| **SimpleFIN Bridge** | Supported | [Connect banks with SimpleFIN](../simplefin/) |
| **Plaid** | Coming soon | Not available yet |

### SimpleFIN Bridge

[SimpleFIN Bridge](https://bridge.simplefin.org/) is a separate paid service.
You connect your banks on its site and it gives you a setup token. Paste the
token into Purser's first-run setup or into **Settings -> Connections**, and
Purser fetches your checking, savings, credit card and brokerage accounts on a
schedule.

- You sign in to your banks at SimpleFIN Bridge, never in Purser.
- Purser exchanges the setup token once for an access address, which it stores
  encrypted on your server and never writes to its logs.
- SimpleFIN Bridge allows 24 fetches a day.

[Connect banks with SimpleFIN](../simplefin/) has the steps.

### Plaid

Plaid is coming soon. **Settings -> Connections** lists it as **Coming soon**
with nothing to select.

## Where the connection lives

Whichever provider you use, Purser fetches from it directly, from your own
server. The connection is never given to an AI provider. An agent you connect
talks to Purser with a token you create; it has no access to the provider or
to your banks. See the [security model](../../explanation/security/).

## Without a provider

Everything else in Purser works without bank sync. You can:

- [import QIF and CSV files](../import-qif-csv/) that you download from your bank;
- [bring your history from Quicken for Mac](../move-from-quicken-mac/);
- enter manual transactions in the register.
