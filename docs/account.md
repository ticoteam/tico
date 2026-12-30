# Your Tico account page

[app.tico.dev](https://app.tico.dev/) is your company’s account page, hosted by Tico on HQ.
It stays available when your Tico server or bot computer stops.
Sign in with your Tico account and select your company from the **Company** menu.
The page shows only companies you belong to.

In Tico, open your account menu at the bottom of the left navigation and choose **Admin**.
Only the owner and admins see it. It appears for organizations using Tico account sign-in, companies with a Tico Cloud account, and self-run servers
linked to a Tico company in Settings. It opens the default browser from the desktop app, or a new tab on the web.
A linked server uses the portal address supplied by its company connection, and a Cloud company uses its account's
billing address when available; otherwise it opens the portal home.
The browser uses its own Tico account session, so you may need to sign in and select your company.

## Credit

Tico Cloud ([tico.dev](https://tico.dev)) is pay as you go, with no subscription and no waitlist. A new company starts
with **$5** of free credit. When you need more, add credit from **Settings → Billing** in Tico, or from
[app.tico.dev/billing](https://app.tico.dev/billing), in **$20** top-ups. Credit pays for Hosting and Tico models.

**Account** shows your balance, the credit you have left, and when each credit expires.

- **Balance** is the live balance, including Tico models usage not yet recorded in an hourly debit.
- A credit labelled **ends end of YYYY-MM-DD (UTC)** includes that whole UTC day.
  For example, credit ending on October 31 expires at 00:00 UTC on November 1.
  If an expiry includes a time, that UTC time is the expiry.

The live balance can fall before the usage tables update, so credit remaining and balance can differ for a while.
Expired unused credit no longer counts toward the balance.

## Low credit and running out

While your credit will last less than two more days at your recent spend, every page in Tico shows
**Low credit · about N days left · Add credit**.

At $0 the company is out of credit, and every page shows **Out of credit · Add credit**:

| Service | What happens out of credit |
|---|---|
| Agent Tools and Tico models | Agent Tools refuse new calls, and no new bot turn starts on a Tico model. A bot on its own subscription or API keys still runs. |
| Routines | Scheduled routines pass until there is credit again. |
| Chat, history and settings | Stay usable. |
| Your account page | [app.tico.dev](https://app.tico.dev/) stays available to check credit and add more. |
| Your data | Kept. Running out of credit does not delete it. |

Agent Tools uses a balance cached for at most five minutes and subtracts each process’s own call costs between refreshes,
so use can run past $0 by up to about five minutes. See [Agent Tools credit rules](ai-gateway.md#credit-and-the-minimum-balance).

Adding credit opens everything again within about five minutes, with no restart.

## Usage

| Section | Shows |
|---|---|
| **Tico models today, by hour (UTC)** | Today’s recorded model charges, grouped by UTC hour. |
| **Servers this month, by day (UTC)** | This month’s recorded server charges, grouped by UTC day. |

An empty section says **No usage yet**.
The server table’s daily plan rate is separate from these recorded charges.

Hosting records one charge per running server per UTC day, at the daily run at 00:05 UTC.
Each server has its own charge. Restarting on a day already charged does not add a second charge for that day.

## Servers

**Servers** lists your **Tico server**, which runs your Tico, and your **Bot computer**, which runs your bots.
Each row shows its address or label, **State**, and **Price**.

| State | Price shown | Open your Tico |
|---|---|---|
| **Waiting**, **Creating**, or **Installing** | Advertised daily plan rate. This does not confirm a running server or a debit. | Unavailable. |
| **Ready** and running | Daily plan rate. | Available on the Tico server row only. |
| **Stopped**, **Failed**, or **Ended** | A dash, with no running price. Earlier charges remain in usage. | Unavailable. |

## Sleep when idle

On a server Tico hosts, an owner or an admin can have Tico stop the server after 1 to 24 quiet hours (2 is a good start)
and stop the bot computers with it (**Stop bot computers too**, on by default). Set it in Settings > Computers, or with
`tico sleep set --hours 2` and `tico sleep status`; `hours` 0 turns it off. A self-run server never shows the setting.

The server is quiet when, for all of those hours, nobody used the app signed in and no run started or ended, and right
now nothing is queued or running, no computer is working on a job, nothing is being sent or due to be retried within
15 minutes (Slack posts, outgoing webhooks) and no routine, time-sensitive Maintenance step, daily system job or release
hour is due in the next 15 minutes. Maintenance wakes the server only for a run where an enabled Update is
due, following the run's schedule and each step's cadence. Pause stops those wakes; a run already going keeps the
server up. Clean up, Check health, Suggest, Improve and other interval housekeeping catch up after a wake.
Tico then records "server.sleep" in History and asks to stop the
server, passing the time of the next routine, Maintenance run, daily job, release hour or send retry as its wake-up time.

A sleeping server starts again when a webhook arrives at an address through Tico Agent Tools (Settings > Providers > Agent Tools > Webhooks), when that routine time comes, or when someone signs in at your account page. A server Tico stopped
because the balance ran out never starts on its own, and webhooks sent to it wait at Tico Agent Tools until it runs again.
If the stop request fails, Health says so and the server keeps running.

## Help with credit

For anything about credit or billing that **Add credit** does not cover, sign in at [app.tico.dev](https://app.tico.dev/)
with the Tico account that belongs to your company, select the company from the **Company** menu, and open
**Support** ([app.tico.dev/support](https://app.tico.dev/support)); it lists your company's support requests. If the
company is missing from the menu, check that you signed in with the account that belongs to it. From inside Tico,
**Help** writes to [Tico support](support.md) too.
