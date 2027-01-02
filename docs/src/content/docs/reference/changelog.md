---
title: Changelog
description: Changes and upgrade instructions for each release of the Purser server, web app, Purser for Linux and Purser for Mac.
---

This file lists every change in each Purser release, for AI agents that help a person use and upgrade Purser and for anyone who wants every detail; it covers the server and web app, Purser for Linux and Purser for Mac. The short notes for people are on each GitHub release: [server and web app](https://github.com/mlamoure/purser/releases), [Linux](https://github.com/mlamoure/purser-desktop-linux/releases) and [Mac](https://github.com/mlamoure/purser-desktop-mac/releases).

## 2027.1.1

Everything here is compared with 2027.1.0.

### Before and after you upgrade

- **Before upgrading:** Follow [Upgrade Purser](../../how-to/upgrade/) for the standard steps. The other entries in this section are specific to 2027.1.1.
- **Before upgrading, everyone:** [Back up your data](../../how-to/backup-restore/#upgrade-and-roll-back) and keep the previous image tag, because database migrations run when the server starts. Rolling back requires restoring that backup, which also takes back what you did since.
- **Before upgrading from a version older than v2026.12.1:** Upgrade the server to v2026.12.9 first and start it once. Then upgrade to v2027.1.1.
- **Before upgrading with Docker Compose:** [Upgrade as usual](../../how-to/docker-compose/#upgrade), and keep your configuration and encryption key. Download the new Compose files too: they name the new version, which is all that changed in them since v2027.1.0.
- **Before updating the desktop apps:** Update the server to v2027.1.1 first, because version 2027.1.1 of Purser for Linux and of Purser for Mac cannot connect to an older server. The oldest app version that a v2027.1.1 server accepts is v2027.1.0.
- **After upgrading, card payments:** Open each scheduled card payment under **Bills & income**, choose **Edit** and look at its **Next three payments**, because the upgrade converts saved schedules and some card payments plan different amounts. Every case is under [What changes for saved schedules](#what-changes-for-saved-schedules).
- **After upgrading, administrators:** The server now asks GitHub about once a day whether a newer Purser is out; GitHub sees your server's public IP address, but no installed version and no financial data. To stop it, turn off **Check GitHub for new versions** under **Settings → General → Server updates** in the web app, or under **Settings → General** in the desktop apps.
- **After upgrading, people who import QIF files:** A class in a QIF file now becomes a tag, where it used to become part of the category's name; a category with a slash in its own name, such as `Gas/Electric`, therefore arrives as category Gas with tag Electric, so rename it in the other program before you export, or merge or delete the tag later. Transactions you already imported do not change, and your agent can help you tag them.
- **After upgrading, people who imported transfers with a class from a QIF file:** Look for transfers written like `[Savings]/Trip`, which counted as spending in one account and income in the other and stay that way. To correct them, purge that import and import the file again, as [Replace an earlier import](../../how-to/import-qif-csv/#replace-an-earlier-import) explains.
- **After upgrading, people with a saved QIF or Quicken import request:** Where its `category_map`, its overrides or its `balance_only_categories` name a category with its class, such as `Food/Trip`, write `Food` instead. The import's preview warns about names in `category_map` that match nothing; see [Classes become tags](../../how-to/import-qif-csv/#classes-become-tags).
- **After upgrading, agents:** Read Purser's tool list again, because `create_schedule` and `update_schedule` now refuse `amount_type`, `estimate_basis`, `payment_amount`, `later_estimate` and `later_window`. Use `amount_from`, `estimate_from`, `estimate_count` and `statement_close_day`.
- **After upgrading, agents with saved instructions:** Correct any notes or skills that create or edit schedules with the old amount names, or that read a low and a high figure from `forecast_balance`. That range is gone, and there is one expected amount.
- **After upgrading, agents that help with card payments:** Tell your person that some scheduled card payments may plan different amounts, and offer to go through them with `list_schedules` and the list under [What changes for saved schedules](#what-changes-for-saved-schedules). `preview_schedule_payments` shows what another choice would plan before anything is saved.
- **After the next nightly run, agents:** Look at the planned payments again. Fixed amounts change during the upgrade, and the other planned payments change at the next nightly run.
- **After upgrading, agents that suggest schedule changes:** If your person should decide, send `propose=true` to `update_schedule` with a `note` that says why. The proposal waits under **Recommendations** until your person chooses **Apply changes**.
- **After upgrading, agents that quote amounts:** Say "about" for an estimate: `amount_estimated` and `next_amount_estimated` say whether an amount is one. `amount_source` and `next_amount_source` say where it comes from.
- **After upgrading, agents that set schedule dates:** Use `timing_varies`, not `date_mode`. `date_mode` is accepted and does nothing.
- **After upgrading, agents that can help with tags:** Offer to tag transactions imported from a QIF file before this release, which keep the class inside the category's name. Create each tag with `create_tag` first and then use `set_tags`, because a name that does not exist is refused, with the nearest ones.
- **After upgrading, agents, about the daily update check:** Tell your person that the server now asks GitHub about once a day whether a newer Purser is out. An administrator can turn it off under **Settings → General → Server updates**.
- **After upgrading the server, agents, about the desktop apps:** Remind your person to update the apps after the server. Purser for Linux 2027.1.0 and the Purser for Mac beta cannot look for updates, so each is downloaded by hand once.
- **Purser for Linux 2027.1.0:** Download the 2027.1.1 Flatpak yourself, under **Assets** on the [releases page](https://github.com/mlamoure/purser-desktop-linux/releases), for the architecture reported by `uname -m`, because 2027.1.0 cannot check for updates. Follow the [installation instructions](https://github.com/mlamoure/purser-desktop-linux#get-purser-for-linux); a newer bundle installs over the old one.
- **Before installing Purser for Linux:** You need Flatpak, a Wayland or X11 desktop with Vulkan support, and a Purser HTTPS address trusted by both your desktop and your browser. If your server uses Purser's built-in certificate, [set up a reverse proxy](../../how-to/reverse-proxy/) first.
- **Purser for Mac beta:** Replace the beta by hand once, because it can't look for updates and its **Purser → Check for Updates…** is dimmed: download the disk image under **Assets** on the [releases page](https://github.com/mlamoure/purser-desktop-mac/releases), quit Purser, open the disk image, drag Purser to your **Applications** folder and choose **Replace**. You stay signed in, and from then on you choose **Purser → Check for Updates…**.
- **Before installing Purser for Mac:** You need a Mac with Apple silicon and macOS 26 or later, and a Purser server on v2027.1.1 or newer, which you can set up from the app if it is new.
- **Before connecting Purser for Mac:** The server needs an HTTPS address with TLS 1.3 that both your Mac and its browser trust. If your server uses Purser's built-in certificate, set up a [reverse proxy](../../how-to/reverse-proxy/) or [Tailscale](../../how-to/tailscale/#connect-the-purser-apps) first.
- **New to Purser for Mac:** Download the disk image under **Assets** on the [releases page](https://github.com/mlamoure/purser-desktop-mac/releases), open it, drag Purser to your **Applications** folder and open Purser. Then follow [Connect to your server](https://github.com/mlamoure/purser-desktop-mac#connect-to-your-server).

### Highlights

- **Purser for Mac:** The app is out of beta, and this is its first full release. From now on it can update itself.
- **Register:** An account opens at a **Today** line, with scheduled transactions and the balance each one leaves above it and recent transactions below it. Drag across the balance chart to see only those days in the list.
- **Tags:** Label transactions for a trip, a project or work that pays you back, then find them and add them up. Tags work in the web app, Purser for Linux and Purser for Mac.
- **Scheduled transactions:** An amount is now set with one **Amount** and one **Estimate from**, and the form shows the next three payments before you save. "≈" marks an estimate, and saved schedules are converted during the upgrade.
- **Needs attention:** Each question is one line with its buttons on it. **Recommendations** and **Done for you** have their own tabs.
- **Transfers:** You can see which account a transfer is waiting on, and choose when Purser calls it late.
- **Bank connections:** You can check and repair the bank connection of one account at a time.
- **Agent conversations:** Each conversation is one timeline that shows what every answer changed. Your agent can also propose a change to a schedule.
- **Update checks:** The server says when a newer release is out, and both desktop apps have **Check for Updates**.
- **API and MCP:** The old names for schedule amounts are refused over MCP. There are new tools for tags, payees, schedules and bank feeds.

### Changes

#### All apps

- **Register:** An account's **All activity** tab (**All Activity** in Purser for Mac) opens at a **Today** line, with recent transactions below it. Scheduled transactions, and anything dated ahead, are above it, and scheduled ones are shaded.
- **Register:** With the list sorted by date, the **Balance** column continues above **Today** with the projected balance that each scheduled payment leaves. The web app marks these balances **Projected**, and they agree with the chart.
- **Register:** One forecast range now sets how far ahead both the balance chart and the list look: **Forecast** with **Off**, **30d**, **90d** or **1Y** in the web app, the chart's **Forecast** range in Purser for Linux, and **View → Forecast** with **Off**, **Next 30 Days**, **Next 90 Days** or **Next Year** in Purser for Mac.
- **Balance chart:** Drag across an account's balance chart to see only those days in the register, or click a single day. The chart marks the days you chose until you clear them.
- **Balance chart:** With the keyboard in Purser for Linux and Purser for Mac, hold `Shift` and use the arrow keys to choose days on an account's balance chart.
- **Balance chart:** A line under an account's chart names each scheduled transaction whose last date is inside the period shown, such as "Ends in this period: Example Payroll, Mar 14, 2027" in the web app. In the web app, scheduled transactions that share a name and end in the period are one entry.
- **Forecast:** The forecast is now one line at the expected amounts. The shaded estimate range, the "Could dip to" warning, the **Upcoming and estimate details** list and the "Estimate" and "Confirmed upcoming" labels are gone.
- **Tags:** A tag says what a transaction belongs to, whatever its category: a trip, a house project, work that pays you back. A transaction can have several tags, and a tag never changes a balance, a category's total or a budget.
- **Tags:** Type in the **Tags** field of a transaction to find a tag or to create one. In the web app, a change of tags on a posted transaction is saved at once.
- **Tags:** Each line of a split has its own **Tags** field, and a tag on a line covers that line's amount. A tag on the transaction covers every line.
- **Tags:** Select several transactions and choose **Tag…** to tag them together; it is in the row's menu or beside the selection in Purser for Linux, and under **Transaction → Tag…** in Purser for Mac.
- **Tags:** Tags appear under a transaction's category. Click one to list everything that has it.
- **Tags:** Filter the **Transactions** page by tag with **All tags** in the web app and Purser for Linux, or with **Tag** in the filter in Purser for Mac.
- **Tags:** Type `tag:maine` in a search box to find transactions with the tag "maine", and `-tag:maine` to leave them out. Put a name with a space in quotes: `tag:"work expense"`.
- **Spending:** Choose **Tags** beside **Categories** and **Payees** on the **Spending** page to compare your tags.
- **Spending:** Choose one tag on the **Spending** page, under **All tags** in the web app, and the whole page is about that tag. It shows income, spending, what is left over, each month and where the money went.
- **Tags:** Put tags on a scheduled transaction, and every transaction it enters or matches gets them.
- **Rules:** A rule under **Rename & tag** (**Settings → Rules → Rename & tag** in the web app) can rename a payee, add tags, or both. Your agent writes the rules that add tags.
- **Settings:** **Settings → Tags** lists your tags, and **New tag** (**New Tag** in Purser for Mac) makes one with a name, a color and a description. You can also edit, merge or delete a tag there.
- **Imports:** The **Review** step of **Import** names the tags a file brings, under "New tags" and "Tags you have". The result says how many tags were created.
- **Imports:** A class with a colon in a QIF file gives several tags: `Food/Trip:Work` arrives as category Food with the tags Trip and Work. A tag you already have is used, whatever its capitals.
- **Scheduled transactions:** When you change the tags of a scheduled transaction, its upcoming payments change at once. Payments already entered or matched keep the tags they have.
- **Rules:** Applying a rule to transactions you already have, which is done through the API, adds its tags to the whole transaction, also when one split line already has the tag. It never adds a tag to a transaction that a person took it off.
- **Scheduled transactions:** A bill, income or transfer has an **Amount** that is a **Fixed amount** or an **Estimate**. A transfer to a loan or a line of credit can also pay the **Current balance**.
- **Scheduled transactions:** The **Amount** of a card payment is the **Statement balance**, **Current balance**, **Minimum due** or a **Fixed amount**.
- **Scheduled transactions:** Where payments are estimated, **Estimate from** says how: the last one, the average of up to 24, **Same time last year** or **An amount I type**. Card payments also have **No estimate**.
- **Scheduled transactions:** The form shows the next three payments before you save, and where each amount comes from. In the web app and Purser for Linux this part is called **Next three payments**.
- **Scheduled transactions:** Set a card's closing day in the schedule's form, under **Statement closes on day**. Purser offers the day your past payments suggest.
- **Scheduled transactions:** "≈" before an amount means it is an estimate, in the register, the chart, **Bills & income** and **Needs attention**. A fixed amount, an amount you set and a closed statement are never marked.
- **Scheduled transactions:** Point at an amount marked "≈" to see where it comes from, such as "Average of the last 6 statements". You can also tap it in the web app, or move to it with `Tab` in Purser for Linux.
- **Scheduled transactions:** Tick **Timing varies** for something you buy regularly but not on a fixed day, such as a refill you order when you run low. Purser waits for the bank transaction, shows how early or late it can match, and counts the next date from your last payment.
- **Scheduled transactions:** **Amount** and **Estimate from** replace **Card payment** and **Later payments** in the form.
- **Scheduled transactions:** **Spending so far** is now **Statement balance** with **No estimate** under **Estimate from**.
- **Scheduled transactions:** **Pay the other account's balance** is now **Current balance**.
- **Scheduled transactions:** **Same statement last year** is now **Same time last year**.
- **Scheduled transactions:** **Statements to average** is now the number beside **Average of the last**, under **Estimate from**.
- **Scheduled transactions:** **Estimate basis** is now **Estimate from**.
- **Scheduled transactions:** **Fallback amount** is now **Amount until there are past payments**.
- **Scheduled transactions:** **Date certainty** is gone from the form; use **Timing varies** instead. In Purser for Linux, a date reads "around" only when the schedule's timing varies.
- **Scheduled transactions:** A new split schedule leaves a difference uncategorized for you to file, instead of adding it to the largest line, unless you choose another line for it. Your existing schedules keep their choice.
- **Needs attention:** The page opens on what waits for you. **Recommendations** and **Done for you** (**Done for You** in Purser for Mac), which has recent automatic matches, are separate tabs.
- **Needs attention:** Each question is one line with its buttons. Select the line to see the details and the figures behind it.
- **Needs attention:** Choose a category for a recent uncategorized bank transaction on its own line, without leaving the page.
- **Needs attention:** When the bank's amount differs from what you scheduled in a split, the match first says where the difference goes, such as "$5.00 less than scheduled. Goes to: Salary". Choose **Change** to pick another category, and tick **Use this category from now on** to keep it for the schedule.
- **Needs attention:** A change that your agent suggests to a schedule waits in **Recommendations**, with the current and proposed values. Nothing changes until you choose **Apply changes** (**Apply Changes** in Purser for Mac).
- **Transfers:** Choose **Transfer details…** in the **⋯** menu of a transfer or a split in the web app, in the row's menu in Purser for Linux, or **Transaction → Transfer Details…** in Purser for Mac, to see each account of the transfer. In the web app, each account says **Cleared**, **Waiting** or **Not tracked**.
- **Transfers:** If the money of a transfer is already in the bank's balance, choose **Mark cleared** beside the account in the transfer's details; your balance does not change. **Undo** takes the mark away.
- **Transfers:** A late transfer says so in the register, such as "Waiting on 2 transfers to clear", in place of "No bank transaction yet". The label appears only after the account's wait is over.
- **Transfers:** Choose how long Purser waits before it calls a transfer late: 3, 7, 14 or 30 days, or **Never**. The setting is **Tell me if a transfer hasn't arrived after** under **Account options → Transfer settings…** in the web app, **Account options → Transfers…** in Purser for Linux, and **Account → Transfer Settings…** in Purser for Mac.
- **Transfers:** Accounts whose bank sends transactions start with a wait of 7 days for late transfers, and other accounts start at **Never**. After the wait, the transfer is listed in **Needs attention**, under **Late transfers** in the web app.
- **Bank connections:** When you connect a bank account, Purser asks the provider for that account before it saves the link, and an account with a zero balance or no activity can connect. If the check fails, your earlier link stays in place.
- **Bank connections:** See one account's bank feed, when it last updated and what to do about a sync problem under **Account options → Bank feed settings…** in the web app, **Account options → Account settings… → Bank feed** in Purser for Linux, and **Account → Bank Feed Settings…** in Purser for Mac.
- **Bank connections:** Disconnect one account from its bank feed and keep its history. In the web app and Purser for Linux, an administrator can also connect that one account to a different bank account.
- **Agent conversations:** Your questions, the agent's notes while it works, its answers and what each answer changed are in one timeline. Open **Conversations** to go back to an earlier one in the web app; the agent panel opens on your conversations in Purser for Linux, and **Conversations** is in the **Agent** menu in Purser for Mac.
- **Agent conversations:** **Details** under an answer shows Purser's own record of what the answer changed, and how to undo a change.
- **Agent conversations:** Your agent can read how a scheduled transaction's payments have varied, and leave a note when it moves or edits a planned payment. It can also propose a change to the schedule.
- **Payees:** Under **Settings → Payees**, choose **Edit display name** to correct a payee's name on past and future transactions and schedules. The bank's text stays as it was, and **Restore original name** takes the change back.
- **Bills & income:** On **Bills & income** (**Bills & Income** in Purser for Mac), accounts are in the sidebar's order, and each transfer is listed once, under the account it is paid from. In the web app and Purser for Linux, each schedule shows its next payment's amount.
- **Overview and Spending:** In the web app and Purser for Linux, select a category in the spending chart on **Overview** to open it on **Spending**. Use the arrows beside the period choices on **Spending** (**Period** in the web app) to go to the period before or after.
- **Investments:** In the web app and Purser for Linux, **Import lots**, opened from **What if I sell…**, fills in the holding's symbol. If a holding is refused, its reasons are listed under it.
- **Desktop app updates:** **Check for Updates** in Purser for Mac and Purser for Linux reads a signed list of releases; the Mac app can install the update, and the Linux app offers the download. Automatic checks are off until you agree ([how to update an app](../../how-to/clients/#update-a-desktop-app)).
- **Server version:** The server's installed version is at the foot of the sidebar. Administrators also see a link there when a newer server is out, and there is no pop-up.
- **Agent tokens:** The page where you create a token says what **read**, **read + write** and **admin** each allow. In the web app, it still advises you to give admin only to something you trust with everything.
- **Support Purser:** A link to GitHub Sponsors is in **Settings** in the web app, in **About Purser** in Purser for Linux, and in **About Purser** and **What's New** in Purser for Mac. It is optional, every feature works without it, and contributions help offset the cost of the AI tools used to develop Purser.

#### Server and web app

- **Docs:** A new page, **How agents work with Purser**, explains the three ways an agent and Purser talk (you ask your agent, you ask from inside Purser, Purser tells your agent when something happens), which clients support each, what each token scope allows and what leaves your server. **Connect an agent** now holds the setup steps only.
- **Agent skills:** A new built-in skill, `orders-and-receipts`, guides your agent through categorizing purchases from order records. When the bank only says "Amazon", the agent reads the orders (you sign in to the retailer yourself; Purser never holds those credentials), matches orders, shipments and refunds to posted transactions across your accounts and cards, proposes splits for mixed purchases, keeps redeemed points and gift balances separate from spending, and lists what it could not match. A second run on the same orders changes nothing.
- **Docs:** Each built-in agent skill now has its own guide with prompts, examples and the permissions it needs, and the home page shows animated example conversations for several of them. The guide **Categorize your Amazon purchases** walks through the orders-and-receipts skill with Amazon.
- **Register:** Every open account starts with a **Forecast** of 30 days, including loans, property and investments, which used to start with the forecast off. A range you chose before is kept.
- **Balance chart:** The days you pick stay shaded on the chart until you choose **Clear dates** or press Esc.
- **Balance chart:** On a touch screen, tap a day on the balance chart, or set a range with the dates above the list.
- **Tags:** In the **Tag…** window for several transactions, a tick means that all of them have the tag, and a dash that only some do, or that it is only on split lines. Tick a tag to add it or clear it to take it off, and choose **Apply**; a dash you leave alone changes nothing.
- **Tags:** Point at a tag under a transaction's category to read its description.
- **Transactions:** Choose **No tag** under **All tags** on the **Transactions** page to list the transactions without any tag.
- **Spending:** With **Tags** chosen on **Spending**, open a tag to see its categories. **No tag** is the spending that none of your tags covers.
- **Spending:** A transaction with two tags counts under both, so the tag lines on **Spending** can add up to more than the **Total**, which counts every amount once. A note under the list says how many transactions that concerns and how much they add.
- **Spending:** A transfer is not spending, with or without a tag.
- **Tags:** Put tags on the lines of a scheduled split as well as on the scheduled transaction. Each transaction it enters or matches gets them, added to any it already has, and a tag you take off stays off.
- **Rules:** A transaction gets one name, from the first **Rename & tag** rule that matches, and the tags of every rule that matches. Your agent writes these rules, and the apps list, pause and delete them.
- **Settings:** **Settings → Tags** shows how many transactions have each tag, and **New tag** offers eight colors. A tag's **⋯** menu has **Edit…**, **Merge into…** and **Delete…**.
- **Settings:** In **Settings → Tags**, **Merge into…** moves everything to the other tag, and **Delete…** takes the tag off everything and keeps the transactions. Both first say how many transactions, scheduled transactions and rules the tag is on, and a rule that does nothing else is deleted with the tag.
- **Imports:** A QIF file's classes come across as tags, on transactions and on split lines.
- **Imports:** A Quicken for Mac file's tags are read too, but that part was built against a made-up file and is not confirmed on a real file with tagged transactions: if Purser cannot find the tags in your file it says "Tags were not found" and imports everything else as before. Tags on investment account rows are not imported, hidden tags come in, and Quicken's colors do not.
- **Transaction history:** A transaction's **History** says who put a tag on or took one off, and when. It also names the rule, the schedule or the imported file when one of those added the tag.
- **Needs attention:** A proposed match says what differs from the schedule, such as "4 days early" or "Amount differs". "Price changed" now appears only for a fixed bill.
- **Needs attention:** Schedule changes that your agent suggests are listed under **Proposed schedule changes** in **Recommendations**.
- **Bank connections:** **Account options → Bank feed settings…** says **Connected**, **Sync problem** or **Manual**, and when the account last updated. **Resolve sync problem** takes you to the next step.
- **Bank connections:** An administrator can choose **Change bank account** or **Disconnect this account** in **Bank feed settings…** to change one account only. Your transactions, recorded balances and other bank links stay.
- **Bank connections:** Pick **Available history** or **Specific start date** when you connect a bank account, to choose where its history starts. Change it later under **Advanced**.
- **Agent conversations:** Switch between **Ask** and **Change** in the message box and continue the conversation.
- **Agent conversations:** A **Changed** box under an agent's answer shows the values before and after.
- **Find transaction:** **Find transaction** looks 30 days either side when nothing closer fits. It lists the exact amount first, then the payee, then the closest amounts.
- **Loans:** On a wide window, a loan's what-if fields sit beside the payoff chart, so the chart stays in view while you type.
- **First-time setup:** The last step points to Purser for Mac as well as Purser for Linux.
- **Docs:** [Connect OpenClaw](../../how-to/connect-openclaw/) is a new page that takes you through connecting an OpenClaw agent. Other pages in the docs link to it.
- **Docs:** [Upgrade Purser](../../how-to/upgrade/) is a new page with the standard upgrade procedure.
- **Docs:** [How much it is](../../how-to/schedules-and-bills/#how-much-it-is) explains how the amounts of scheduled transactions work.
- **Docs:** The SimpleFIN page explains how to add a second SimpleFIN connection for another person's accounts.
- **Docs:** The desktop apps page says that a reverse proxy must offer TLS 1.3 for Purser for Mac.
- **Contributing:** Contributions are welcome. The short terms for outside code are under [Contributing](https://github.com/mlamoure/purser#contributing) in the README.

#### Purser for Linux

- **Balance chart:** **Show all days** clears the days you chose on an account's balance chart.
- **Balance chart:** Scheduled days are now thin ticks directly under the chart, in line with their dates.
- **Register:** The "Expected" label is gone from register rows. The shading and the calendar icon show what is planned.
- **Tags:** Press `t` to open **Tag…** for the selected transactions, tick or clear tags in the sheet, and press `Ctrl+Enter` to apply.
- **Tags:** Tag colors follow your desktop's accent color, so they can differ a little from the web app's.
- **Register:** **Recommended match…** in a row's menu shows where a match's difference goes, and offers **Change** and **Use this category from now on**.
- **Needs attention:** A schedule change that your agent suggests shows the current and proposed values side by side, with the agent's note. Choose **Apply changes**, **Snooze 30d** or **Reject**.
- **Needs attention:** On a late transfer, choose **Find transaction** or **Mark cleared**.
- **Bank connections:** Administrators can connect, change or disconnect one account under **Account options → Account settings… → Bank feed**. Disconnecting keeps your register.
- **Agent panel:** Asking your agent from a row or a page opens a new conversation in the panel.
- **Agent panel:** If the agent is working on a change while you are elsewhere, a line above the page says so, and **Show** takes you to it.
- **App updates:** Choose **About Purser → Updates…**, then **Check for Updates**, to look for a new version of the app. After you sign in, the app asks once whether to check daily, and checking is off until you agree.
- **App updates:** Purser for Linux verifies the signature on the release list and offers only a version your server accepts. It never installs anything for you.
- **Server version:** The link that administrators see at the foot of the sidebar opens the release notes of the newer server version. To turn off the server's daily check, use **Check GitHub for new versions** under **Settings → General**.
- **Investments:** A holding's page now shows **Your gain on it** and **Dividends paid**, as the web app does.
- **Connecting to a server:** After you choose to trust a server's certificate, the app says before sign-in that your browser must trust the address too. If the browser shows a certificate warning, stop.
- **Feedback:** For questions and help, join the [Purser Discord](https://discord.gg/4YnFWRaSvq), or [report a problem](https://github.com/mlamoure/purser-desktop-linux/issues) with your desktop environment, app and server versions, and steps to reproduce it. Remove financial details and connection links from any screenshots or logs before sharing.

#### Purser for Mac

- **App updates:** Choose **Purser → Check for Updates…** to look for a new version, and decide yourself when to install it. The app only offers versions that work with your server, so update the server first.
- **App updates:** Purser for Mac asks once whether it may check GitHub every day. You can change your answer in **Settings → General**.
- **Register:** The **Today** line in **All Activity** shows today's balance. A late planned transaction sits just above the line, marked **Late**.
- **Balance chart:** The line under an account's chart that names the scheduled transactions ending in the range shown is called **Ends in this period**.
- **Balance chart:** Point at a scheduled day on the chart to see its amounts, now that **View → Show Estimate Details** and its sheet are gone.
- **Balance chart:** On an account's chart, Shift with the arrow keys now chooses days. Page Up and Page Down move by a week.
- **Tags:** Choose **Transaction → Show All with Tag** to list everything that has a transaction's tag.
- **Tags:** In **Settings → Tags**, merge two tags with **Merge into…**, or delete one.
- **Tags:** Your agent can search and report by tag too.
- **Needs Attention:** Each line shows the payee, why it is there, the date and the amount.
- **Needs Attention:** On a late transfer, the button is **Mark Cleared**.
- **Transfers:** Click a label such as "Waiting on 1 transfer to clear" in the register to see each account of the transfer.
- **Bank connections:** **Account → Bank Feed Settings…** shows the bank account behind the register and its last successful update. If there is a problem, it says what is wrong, and **Resolve Sync Problem…** takes you through it.
- **Bank connections:** In **Account → Bank Feed Settings…** you can also change the start date, reverse the bank's amounts, or disconnect this one account and keep its history.
- **Agent conversations:** Each answer has its own box with what changed, and **Details** shows the full record. If you look away while your agent works, a line above the page says how it is going, and **Show** opens the conversation.
- **Agent menu:** **Requests** is now **Conversations**, and **New Thread** is now **New Conversation**.
- **Users:** An administrator can choose **Disable…** in a person's menu in the **Users** settings, which signs them out everywhere at once and keeps what they entered. **Enable…** lets them sign in again, with a one-time code for a new password.
- **Settings:** If you are an administrator and this Mac signed in without your account's permissions, **Settings** says so once at the top, and offers to sign in again.
- **Toolbar:** **Dates** has its own toolbar button on an account and in **Transactions**, and is no longer inside **Filter**; **View → Dates…** opens it too. If you customized the toolbar and don't see it, add it with **View → Customize Toolbar…**.
- **Account balances:** An account shows Purser's balance at the left and the online balance at the right, with what is not cleared and any difference between them.
- **Connection messages:** If an account's balances may be out of date, the account says so, with the reason under **Details** and a **Try Again** button. A line says when live updates are paused.
- **Connection messages:** If the app can't reach your server when it opens, it says so and lets you try again.
- **Server version:** Administrators can turn off the check for a newer server release in **Settings → General**.
- **Unsaved changes:** Purser asks before you quit or close a window with an unsaved form or edit.
- **Investments:** **Dividends paid** is the new name for **Paid out to cash** on a holding, because the figure also counts dividends reinvested in new shares. No figure changed.
- **Accessibility:** Checking the app with VoiceOver and with the keyboard alone is not finished. Tell us what doesn't work.
- **Exported files:** Exported files always use a decimal point, with commas between the columns. If your region writes decimals with a comma, Numbers can misread them; for example, it can read 0.875 as 875.
- **Your data:** The app works with your live accounts, so an edit changes your server and your other devices. Your financial information goes only to your Purser server, and the app has no telemetry and sends no crash reports.
- **Your data:** The app contacts GitHub for updates when you ask, or every day if you allow it. It sends no account data or server address with the check.
- **Feedback:** For questions and help, join the [Purser Discord](https://discord.gg/4YnFWRaSvq), or [report a problem](https://github.com/mlamoure/purser-desktop-mac/issues) with your macOS, app and server versions, and the steps to reproduce it. **Help → Copy Logs** copies the app's logs; remove financial details and connection links from anything you share.

### Fixes

#### All apps

- **Scheduled transactions:** In the web app and Purser for Linux, a new schedule starts on your household's today. Before, one made in the evening in the Americas could start a day late.
- **Imports:** In the web app and Purser for Linux, the import's **Review** step says when an account's amounts will be flipped.
- **Imports:** In the web app and Purser for Linux, when you change the target of an account in a Quicken import, the cutoff date of the old target no longer stays behind. Before, it could leave transactions out.

#### Server and web app

- **Record balance on a loan or property:** Recording a balance now counts a payment you entered that is still pending, with or without a bank feed. Before, the account read off by that payment (a loan at -800.00 instead of -900.00 in one case) until the next sync, and for good on an account with no feed. If an account with no feed is already off, record its balance once more.
- **Forecast:** When the card's side of a scheduled card payment is matched before the paying account's debit has posted, the paying account's forecast keeps the payment until the debit arrives. Before, the forecast showed that money as still available for one to a few days.
- **Transfers:** After you choose **Unlink transfer**, the two transactions stay apart when you later rename either side, when a category rule files the deposit, or when the bank posts a pending transfer. A pending bank payment that was changed into a transfer, posted and then renamed also keeps its own bank transaction.
- **Agent tokens:** The OpenClaw steps shown with a new token use a command that current OpenClaw accepts, and link to the **Connect OpenClaw** guide.
- **Transfers:** A bank transaction that you changed into a transfer keeps its link to the bank after you rename its payee or edit it again. Before, the next bank payment of the same amount was taken into it, so one payment was missing from the register, and such a transfer could be voided. A payment that was already taken into such a transfer does not come back by itself: choose **Unlink transfer** on the transfer to bring it back.
- **Scheduled transactions:** After you clear a credit card's closing day, a scheduled payment set to **No estimate**, or one with no amount and no past payments, no longer keeps the old statement amounts in the schedule and the forecast. Leftovers of that kind go at the first nightly run after the update. Amounts or dates you set yourself, and recorded statements, stay, and a planned payment you or your agent wrote on stays with no amount.
- **Scheduled transactions, apps still on 2027.1.0:** In a 2027.1.0 app, the schedule form's preview now agrees with what saving plans. Nothing changes in the current form.
- **Transfers:** A transfer you entered by hand between two connected accounts is now counted once when both banks post it, if Purser matches on its own when certain. Before, both balances counted it twice until you accepted a match. With **Recommend**, it still waits for you to accept the match for each side.
- **Matches:** A category you chose is no longer replaced when a bank transaction matches a line of a split. Purser asks you instead.
- **Bills:** A bill you marked paid on a loan or property with a bank feed is no longer reported late.
- **Loans and property:** An entry made as posted on a loan or property with a bank feed no longer counts twice when the lender sends its own transaction. Purser keeps the entry pending, so the two can match.
- **Scheduled transactions:** A card payment set to **Minimum due** with no amount is now estimated at 40.00, or 1% of the statement when that is more. Before, it planned the whole statement.
- **Scheduled transactions:** A card payment set to **Current balance**, on a card with no closing day, now uses what the card owes today for the next payment only. Before, every payment was the estimate.
- **Bank imports:** Bank imports, and **Map account** for an existing account, are much faster on a long history, and the button says **Verifying…** while it works. Contributed by @davidski ([GitHub #33](https://github.com/mlamoure/purser/pull/33)).
- **Imports:** A transfer written with a class in a QIF file is now recognized as a transfer. Before, it counted as spending in one account and income in the other, and rows imported earlier stay that way.
- **Bank connections:** With two bank connections, re-fetching lists only the accounts of the connection you chose.
- **Accounts:** Deleting an account no longer leaves amounts on other accounts that a reconcile counts as not cleared.
- **Accounts:** The server command `purser admin delete-account` can delete an account that a scheduled transaction pays into; the schedule is deleted with it, and the dry run lists it. Before, this ended in a database error.
- **Spending:** The monthly **Spending** chart shows a month whose refunds are more than its spending as a bar below zero. Before, it had no bar.
- **Investments:** **Import lots**, opened from **What if I sell…**, no longer needs a symbol column in the file: it fills in the holding's symbol when there is none.
- **Sign-in:** **Set your password** with a one-time code fills in your email when you are signed in.
- **Sign-in:** A single sign-on that is cancelled or refused now shows a page with a plain sentence and a way back. Before, it showed raw data.
- **Live updates:** The web page notices when its live connection has died, and connects again. Before, it could keep showing old figures until you reloaded it.
- **Transactions:** The date filters on the **Transactions** page no longer cut off their calendar icon.
- **Agent conversations:** When your agent renames a payee across past transactions, its answer can now list those changes. Before, Purser refused the answer.
- **Agent conversations:** **Details** under an agent's answer no longer names a tool where it should say how to undo a change.
- **Agent sign-in:** An agent that sends a malformed sign-in header gets a proper refusal (401), not a server error.

#### Purser for Linux

- **Sign-in:** If your server does not answer when the app starts, you stay signed in, and the app shows the reason with **Try again**, **Sign out** and **Connect to a different server**. Before, it showed the Connect screen as if you had signed out.
- **Sign-in:** You can sign out on this computer while the server is unavailable.
- **Connecting to a server:** Connecting to a different server keeps your current sign-in until you trust the new one, so **Cancel** returns you to where you were. A connection link to another server now asks first.
- **Live updates:** A value that changed and changed back while the connection was down no longer stays wrong on screen.
- **All accounts:** The **All accounts** page no longer keeps an error above accounts that have loaded correctly.
- **Charts and Investments:** Charts and the **Investments** page load again by themselves after a reverse proxy answered with an error, as it can while the server restarts.
- **Overview:** **Coming up** on **Overview** no longer shows its loading line together with an error.
- **Plaid keys:** Saving or removing Plaid keys no longer waits 15 minutes for a server that does not answer.
- **Bills & income:** With the agent panel open in a narrower window, **Bills & income** shows the next date and **Status** in full, and **⋯** no longer covers them.
- **Spending:** **Month by month** in **Spending** opens with the month you are looking at in view, not the oldest months.
- **Register:** The **Not cleared** tab is no longer cut short on a display at 1.5x scaling.
- **Transaction lists:** Where a list still shows an "Expected" label, it no longer wraps over the memo.
- **Charts:** The card that appears over a chart stays inside the window when a transaction has a long description.
- **Matches:** A match now says what differs, such as "4 days early" or "Amount differs". Before, some differences had no label.
- **Needs attention:** A split's account line now says "From" when the money comes from that account. It always said "To".
- **Imports:** In an import, `Enter` in an account's picker chooses the highlighted account. Before, it opened **Options…** and lost the choice.

#### Purser for Mac

- **Balance chart:** A day you clicked on the balance chart lets go when you click it again, click outside the chart or clear the dates. Before, only Escape let go.
- **Sheets:** Escape closes three sheets that have only a **Done** button: **Match Split Entries** with nothing to match, the comparison of bank balances, and the links a rule made.
- **Matches:** A match no longer lets you confirm a newly chosen category before its figures are shown. Before, it could record a category other than the one on screen.
- **Matches:** In a proposed match, a split line that moves money to an account now reads "Transfer to", not "Transfer from".
- **Search:** The search field on a page that lists the transactions of a link now says that it searches every account.
- **Connecting to a server:** If you use a second address that your server allows, such as a Tailscale name, the app no longer tells you to change the server's public address. Following that advice could break sign-in at the main address.
- **Agent conversations:** The list of agent conversations stays readable when a later server sends a value the app does not know.
- **Help menu:** When **Help → View Server Release Notes** is dimmed, it now says why.
- **Help:** The Help page about bills no longer shows two fields of the form as if they were menu commands.

### What changes for saved schedules

The upgrade saves each of your schedules as one of the new choices, and most plan the same amounts as before. The cases that read or plan differently are listed here and [in the docs](../../how-to/schedules-and-bills/#if-you-upgraded-from-202710).

- **The card's whole balance, every month:** becomes **Current balance** with the average of the last 6, and the next payment stays as it was while later ones are an average. With no closing day and no past payments, later payments take the schedule's amount, and without one they are not planned.
- **Spending so far, with an estimate for later payments:** becomes **Statement balance** with that estimate, and the second payment adds your usual daily spending. Choose **No estimate** to leave it out.
- **Statement balance, with no estimate for later payments:** becomes **Statement balance** with **No estimate**, and the second payment is only what is charged so far, without your usual daily spending.
- **A fixed amount or a minimum due, with no estimate for later payments:** becomes **Fixed amount** or **Minimum due**, and it is planned every month.
- **A minimum due you typed, on a card with a closing day, with any estimate for later payments except the average of 6:** becomes **Minimum due**, and each payment after the next statement is the amount you typed, or the average of the last 6 statements when that is less. Where that average is zero, only the next payment is planned.
- **Statement balance or Current balance, with a number of statements other than 6 kept behind last year's statement or a typed amount:** becomes that same choice without a number of its own, and two figures now come from the last 6 statements. They are the daily spending in the payment after the closed statement, and the average used when there is no statement from a year ago.
- **Statement balance or Current balance, with a typed amount and an average for later payments, on a card with no statement yet:** stays that same choice, and payments in later months are the average of past payments, not the amount you typed.
- **A fixed amount, on a card with a closing day:** becomes **Fixed amount**, and it is the amount you typed, even when the statement is smaller.
- **A fixed amount or a minimum due, on a card with no closing day:** becomes **Fixed amount** or **Minimum due**, and it is the amount you typed, not an average or the balance.
- **The whole balance of a savings or checking account:** becomes **Estimate** with the average of the last 3 payments, and it plans that average, or the schedule's amount while there are no past payments.
- **A payment whose amount or date you changed, or one with a recorded statement:** keeps its amount.
- **A planned payment that now has nothing to estimate from:** is removed. If you added something to it, such as a memo or a reminder, it stays at 0.00 until you type an amount or the schedule has one.
- **When the amounts change:** fixed amounts change during the upgrade, and the other planned payments change at the next nightly run.
- **How to check a card payment:** open it under **Bills & income** and choose **Edit** to see its **Next three payments**.
- **Going back to an older version:** installing the older version again does not bring the old schedule settings back. Only restoring a backup of the server from before the upgrade does.

### API and MCP changes

Every tool with its arguments is in the [MCP tools reference](../mcp-tools/).

- Tool descriptions (MCP): Every tool description longer than 1,200 characters now opens with what an agent must know to use the tool: what it does, the arguments that are easy to get wrong and the rule it must not break. Some clients pass only the first 1,200 characters of a description to their model.
- `create_transaction` (MCP), `POST /transactions` (REST): On a loan or property account with a bank feed, a request for `posted` is recorded as pending, or as expected if dated ahead, so the lender's own transaction can match it.
- `amount_from`, `estimate_from`, `estimate_count`, `statement_close_day` (REST): Schedules accept and return these fields for amounts. A call that sends them together with any of the older amount names is refused.
- `amount_type`, `estimate_basis`, `payment_amount`, `later_estimate`, `later_window` (REST): These older names still work for one more release. A request with them is saved as the new choice it means, so it can read back differently.
- `create_schedule`, `update_schedule` (MCP): Only the new amount names are accepted. An old name is refused, and the message gives the new ones.
- `list_schedules` (MCP): It returns the new amount names.
- `POST /schedules/next-payments` (REST), `preview_schedule_payments` (MCP): They return the payments that a choice of amount would plan.
- `GET /schedules/amount-form` (REST): It returns the choices for a schedule's amount, with their labels.
- `amount_estimated`, `amount_source`: Transactions have these fields, which say whether an amount is an estimate and where it comes from.
- `next_amount`, `next_amount_estimated`, `next_amount_source`, `next_due_estimated`: Schedules have these fields for the next payment. A fixed amount can no longer be marked as an estimate.
- `date_type` (REST), `date_mode` (MCP): The field is accepted and does nothing.
- `timing_varies`, `timing_window`: Schedules accept `timing_varies` and return `timing_window`.
- `bill.late` (event): For a schedule whose timing varies, the event waits until `timing_window` has passed. For a transfer, it follows the account's `transfer_alert_days`, as the **Late transfers** list in **Needs attention** does, and is not sent when that is 0 (never).
- `on_difference`: Split schedules accept `uncategorized`, which is now the default for a schedule given its first lines. Naming a line or a target, or a line that pays a loan, still means `line`.
- `PATCH /schedules/{id}` (REST), `update_schedule` (MCP): Send `propose=true`, with a `note` if you like, to propose a schedule change instead of making it.
- `get_schedule_history` (MCP): It returns the gaps and amounts of a schedule's past payments.
- `forecast_balance` (MCP), `purser://forecast`: They no longer send the estimate range. The REST fields for the range stay but are empty.
- `GET /forecast`, `GET /accounts/{id}/charts/balance` (REST), `forecast_balance` (MCP): They return `schedules_ending`.
- `GET /tags`, `POST /tags`, `PATCH /tags/{id}`, `DELETE /tags/{id}`, `POST /tags/{id}/merge` (REST): They keep the list of tags.
- `list_tags` (MCP), `GET /tags` (REST), what a tag is on: Beside the number of transactions, they give `schedules` and `rules`, the number of scheduled transactions and rules with the tag. `list_tags` leaves out either one when it is zero.
- `POST /tags/{id}/merge`, `DELETE /tags/{id}` (REST), the answer: Both answer `{transactions, schedules, rules}`, the number of each that the tag was on.
- `tags` (transactions): Transactions and split lines carry `tags`. A name that does not exist is refused with the nearest ones.
- `PUT /transactions/{id}/tags`, `POST /transactions/selection/tags` (REST): The first sets one transaction's tags, and the second changes the tags of many at once.
- `tags` (schedules and rules): Schedules, their split lines and rename rules accept `tags`.
- `create_schedule`, `update_schedule` (MCP), `tags`: Both accept `tags`, and `tags` on each item of `lines`. In `update_schedule`, `tags` is the whole list from now on, and `[]` clears it.
- `list_schedules`, `list_rules` (MCP), `tags`: They show the tags of each schedule and rule.
- `propose_rule` (MCP): It accepts `tags`.
- `propose_rule` (MCP), `past_transactions`: For a rule with tags, the answer says how many recorded transactions the rule would tag. It counts to 5,000, and then says "at least".
- `GET /rules` (REST), `payee_name`: A rename rule may now have `payee_name: null`, which is a rule that only adds tags. A client that expects a string must handle it.
- `POST /rules/{id}/apply-history` (REST): For a rule with tags, it answers `tagged`, the number of transactions that get a tag.
- `GET /transactions` (REST), by tag: It accepts `tag`, or `tag:` in `q`. `untagged=true` returns the transactions with an amount that no tag covers.
- `GET /spending/summary`, `GET /charts/spending` (REST): Both accept `tag`, and the summary accepts `group_by=tag`. Grouped by tag, `no_tag` is what has no tag, and `overlap` says how many transactions count under more than one tag and how much that adds.
- `list_tags` (MCP): This new tool lists the tags and needs the read scope.
- `create_tag`, `set_tags` (MCP): These new tools need the write scope. `create_tag` is the only tool that makes a tag.
- `set_tags` (MCP), `transaction_ids`: It takes 1 to 500 ids in a call, and changes all of them or none.
- `search_transactions`, `spending_summary` (MCP), by tag: Both accept `tag`, and `spending_summary` accepts `group_by="tag"`.
- `create_transaction`, `split_transaction` (MCP): `create_transaction` and the lines of `split_transaction` accept `tags`.
- `tags` (what agents see): The transactions an agent reads carry their tags. Tag names and descriptions are given to agents as category names are.
- `/import/qif`, `/import/csv`, `/import/quicken` (REST), `tags`: Their previews and results carry `tags: [{name, transactions, created}]`, the tags the file brings, how many transactions each goes on and whether the import creates it.
- `/import/qif`, `/import/csv`, `/import/quicken` (REST), `warnings`: QIF and CSV previews and results now carry `warnings` too, as Quicken's do. The new codes are `tags_not_found` and `category_map_unmatched`.
- `/import/qif`, `/import/quicken` (REST), tag names: A file with a tag name over 500 characters is refused with 422.
- `spending_summary` (MCP), `period`: The tool now limits the dates to `period`, such as `this-month` or `this-year`, also without a `baseline`. A `period` together with `start` or `end` is refused.
- `spending_summary` (MCP), `baseline`: `baseline="last_year"` adds the same dates a year earlier.
- `GET /matching/{id}/preview` (REST): It shows a match with another category for its difference.
- `difference_category`, `keep_for_schedule`: Confirming a match, `POST /matching/match` and MCP `match` and `decide_suggestion` accept both fields.
- `GET /expected/{id}/candidates` (REST), `payment_candidates` (MCP): They widen to 30 days by themselves when you leave out `days`.
- `GET /transactions` (REST), `search_transactions` (MCP), for the register: They accept `register_view`, `register_section` and `forecast_days`.
- `GET /attention/late-transfers` (REST), `needs_attention` (MCP): The endpoint lists late transfers, and the tool has the group `late_transfers`.
- `transfer_alert_days`: Accounts accept 3, 7, 14, 30, 0 for never, or `default`.
- `GET /accounts/{id}/bank-feed`, `POST /accounts/{id}/bank-feed/disconnect` (REST), `disconnect_bank_feed` (MCP): They show and end one account's link to its bank feed.
- `use_available_history`: Mapping an account accepts this field. Mapping now contacts the provider first.
- `GET /payees/manage`, `PATCH /payees/{id}/display-name` (REST), `find_payees`, `correct_payee_display_name` (MCP): They find a payee and correct its name.
- `GET /agent-requests/{id}/changes` (REST): Each change has the `answer_id` it belongs to. The conversation list returns the subject and the latest message.
- `Authorization` (header): A header that cannot be read is answered with 401 on the MCP address. Before, it was a 500.
- `GET /updates` (REST): This endpoint about server updates is for administrators.
- `PUT /config` (REST): It accepts `update_checks_enabled`.

### Deprecations

- `amount_type`, `estimate_basis`, `payment_amount`, `later_estimate`, `later_window` (REST): accepted for one more release, and already refused over MCP. Use `amount_from`, `estimate_from`, `estimate_count` and `statement_close_day`, and never send both kinds in one call.
- Estimate range fields of the forecast (REST): still present but empty, with no end date given, and already gone from MCP `forecast_balance` and `purser://forecast`. Use the one expected amount.
- `date_type` (REST), `date_mode` (MCP): accepted with no effect, with no end date given. Use `timing_varies`.

### Contributions

- **@davidski** contributed the faster bank imports and **Map account** ([GitHub #33](https://github.com/mlamoure/purser/pull/33)), and had the idea for tags ([GitHub #26](https://github.com/mlamoure/purser/issues/26)). Thank you.
- **@Sithlord82** proposed a running balance on upcoming transactions ([GitHub #24](https://github.com/mlamoure/purser/pull/24)). Thank you.
