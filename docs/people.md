# People and access

Owners and admins manage the roster in **Settings > People**. The page shows each person's role and flags
anyone whose sign-in is off. Roster and access changes take effect without restarting Tico.

## Roles

Every human on the team is an **Owner**, an **Admin** or a **Member**. Members can add teammates at the team's email domain and
create and manage their own bots; Admins manage humans, computers and every bot but the built-in ones; the Owner does
everything. The full rules, including per-bot See, Read and Write, are in [permissions](permissions.md).

## Settings > People

- **Add person.** Enter an email address and, optionally, a name. **Add** puts the person on the roster and lets them sign
  in. Where Tico can send email invites, the button says **Invite** and also sends a sign-in link.
- **Joining.** Under **Who can join**, the owner can choose **Invited** or **Anyone at** the company domain when one is
  available. Switching back to **Invited** asks for confirmation. It takes the company domain off the allow list and
  keeps existing roster entries and other allow-list entries. Someone with an allowed verified email or domain joins
  the roster on first sign-in (audit event `person.joined`).
- **People.** Open a person's row to see their sign-in permission and available actions. The owner can change a teammate's
  role between **Admin** and **Member**, choose **Make owner** for an eligible teammate, or choose **Change email** on
  their own row. Owners and admins can [send an invite](#invites) where supported. The page shows sign-in permission
  without a switch or a record of whether the person has signed in. To change it, see [Turn sign-in back on](#turn-sign-in-back-on).
  Per-person bot creation and coworker adding permissions are managed through the [API](#api).
- **Remove** (on an active person's row, owner only) marks them as left. They drop off the team chart, their API tokens
  are revoked, and they can no longer sign in. The model plans they connected are removed, so the bots on them lose
  that model, and their direct reports move up to their manager.
  The dialog lists all of that before you press it: the plans and the bots on each, the reports and where they go, the open
  tasks and asks that wait on them, their message bot and the groups they lead. Owners and admins (and a bot whose operator
  is one) read the same list with `tico human remove <person> --preview` (or `tico human leaving <person>`) or
  `GET /api/v2/humans/{id}/leaving`, which changes nothing. Remove waits until the list has loaded.
  **Restore** (under **Left**) brings them back (their old tokens stay revoked), moves their reports back to them (except
  anyone whose manager someone set by hand since), and names each plan that went: they reconnect it in Settings > Providers, then the
  bots it names are set to it again.
- **Remove** (under **Left**, owner only) deletes someone added by mistake for good, with their unused tokens, sent invites
  and allow-list address. Only a left human with no history can be removed: nothing they did (an event, a message, a task, an
  answer, a used token) or that names them anywhere else, and not synced from a directory. A seat that reports to them
  is
  not history: Remove moves those seats to their manager, or to the owner removing them, and each move is logged. Anyone else stays as left (`Has history; stays as left`). The audit event `person.removed`
  keeps their name and email.
- **Agents a person** under **Joining** sets the active bot limit, 25 by default. A team still on the old default of 5 is moved to 25 once on upgrade;
  a 5 someone set by changing it from another number, and any other number, stays.
- **Directory sync** (owner only) sets where Tico gets people and shows the latest sync. See [Directory sync](#directory-sync).

## Turn sign-in back on

Someone marked **Sign-in off** stays on the roster. If the person is in **Left**, use **Restore** to bring them back to
the roster. If their row still says **Sign-in off**, turn sign-in back on separately.

Set up the [Tico CLI](cli.md) with the company owner's personal API token. Run `tico api GET access` and find the
person's `id` in `people` by checking their email. For someone whose `sign_in` is false and `left` is false, run the
following command with that ID in place of `PERSON_ID`.

```sh
tico api POST access/humans/PERSON_ID '{"sign_in":true}'
```

This updates the existing person and preserves their role.

## Sign-in matching

With a Tico account sign-in, the install remembers which account each person signed in with. The next sign-in matches that
account first, then the email. A person who changed their address keeps their place and the address moves to the new one,
unless someone else on the roster already has it. Without a Tico account, the email alone decides.

## Tico account

When the install signs people in with a Tico account, it sends the account the list of people who may sign in: their email and
role. Bots, people marked as left and people with sign-in off are not sent. The list goes about ten seconds after each change and
once a day. The account uses it to show a person their companies after they sign in at tico.dev. It never gives anyone access here:
this install's list does.

## Transferring ownership

The owner picks an active human, ticks whether they stay an Admin, and types the new
owner's email to confirm. On commit the new owner is the owner at once, in the same transaction that
writes the `owner.transferred` audit event. The previous owner becomes a normal human. Owner-only
routes, the runner rule that only the owner's computers host any bot, setup's computer wiring,
the credential administrators (the owner and the Admins, when `TICO_CREDENTIAL_ADMINS` is unset), email and calendar defaults
all read the owner in force. A computer stays with the human who enrolled it: if a bot the new
owner owns was placed on the old owner's computer, reassign it in Settings > Computers.

## Change the owner's sign-in email

The owner can move to another sign-in address (a new Google account, say) and stay the same person: every task,
comment, answer, thread, bot and role stays theirs. It is not a transfer, and no second person is made.

**First, set up the new address in Cloudflare Access.** Tico doesn't sign anyone in itself: Cloudflare Access (or
Cognito, or your OIDC provider) checks who you are, then tells Tico your address. Add the new address, or its Google
login method, to the Access application's policy. Then check it, one of two ways:

- **Tico would not let the new address in on its own** (neither the address nor its domain is allowed): in a private
  window, sign in to Tico with the new address. Tico's
  "not on the roster" page means Cloudflare let the address through; that is what you want for now.
- **Tico would let it in** (a new address at your own company's domain, usually): don't sign in to Tico with it yet.
  That sign-in would join the address as a second person, and Tico then refuses the change because the address
  belongs to someone else. Check it at Cloudflare instead, with the Access application's policy tester for the new
  address.

For the same reason, don't add the new address on this page or to the allow list first. If a second person did join
with the new address, first give that person another email nobody uses: ask Agent Ops (you confirm its card), or call
`POST /api/v2/access/humans/<their id>` with `{"email": ...}`. Then mark them as left and make the change below.

**Then change it.** Signed in with your current address, open your row in **Settings > People** and choose
**Change email**. Type the new address twice and confirm. Only the owner sees this, signed in as
themselves: not through an API token, Agent Ops or the Assistant. Behind Cloudflare Access you are signed out at once;
sign in again with the new address.

One transaction changes every copy of the address, or none of them if any step fails:

- the person's email on the roster and in `humans`, with the same id;
- the `owner` record: a new revision whose `history` keeps the old address;
- the allow list and the Admins, where the old address was on them;
- meetings filed for you, a meeting delivery you asked for, and your Granola connection.

The `owner.email_changed` audit event records who did it, when, the old and new addresses and the new revision.

**The old address stops signing in when you confirm. There is no grace window.** A window where both addresses sign
in as the owner would be a second key to the owner's account for as long as it lasts. The old address keeps working
right up to the change, and checking the new address first (above) is what stops a lockout. If something goes wrong
anyway, the command below gets you back in. The old address never joins as a new person, not even at an allowed
domain or from a directory sync or SCIM, so a stray sign-in with it can't split you in two. To give the old address to
someone else, add it on this page.

Things Tico doesn't change:

- **Mail.** A mailbox is a mail account, not a sign-in. Your archived mail stays under the old mailbox; the owner still
  sees every mailbox. If your mail also moved, reconnect Google mail. A message bot that reads your mail keeps reading the
  old mailbox: when it read it by your sign-in address, the change writes that mailbox into the bot's settings. Change
  its mailbox when your mail moves too.
- **Slack.** The Slack gateway matches the email on your Slack profile. Change it there to the new address too, or
  your Slack messages to bots are refused.
- **Server settings.** If `api.env` sets `TICO_CREDENTIAL_ADMINS` or `TICO_LOCAL_OWNER_EMAIL` to the old address,
  change it and restart. Restart a computer that imports meetings for you, so it posts under the new address.

**To change it back,** do the same with the old address (it must still be allowed in Cloudflare Access).

**Locked out?** On the server, run this. It needs no sign-in, prints what it would change, and changes nothing until you
add `--apply`. The running server picks it up on its next request, with no restart:

```sh
python -m backend.manage owner-email /data/hub.sqlite --to old@company.com           # shows the change
python -m backend.manage owner-email /data/hub.sqlite --to old@company.com --apply   # makes it
# Docker: docker compose exec server python -m backend.manage owner-email /data/hub.sqlite --to old@company.com
```

It runs the same checks and writes the same audit event as the app, with actor `host`. Don't edit the database by
hand.

## Where it is stored

Two revisioned records in `registry_metadata`, like the AI provider choice:

| Key | Holds |
| --- | --- |
| `owner` | the owner's email, revision, who changed it, earlier revisions (`history`), and the old addresses an email change retired (`retired`) |
| `access` | `allowed`, `allowed_domains`, `admins` (also as `bot_admins`), `member_bot_limit`, revision |

`TICO_OWNER_EMAIL` and `registry/hub-access.yaml` only seed them on the first boot (or when
upgrading a database that has neither). Once the records exist those settings are never read again, so
editing `api.env` or the file changes nothing. `private_owners` and `routing_permissions` in
`hub-access.yaml` are no longer read: who may see, read and write to each bot is set per bot in Settings > Agents
([permissions.md](permissions.md)).

## Add a human behind Cloudflare Access

To add a human teammate and let them sign in, choose **Add person** in **Settings > People**, enter their
email and press **Add**. Also allow that email in your Cloudflare Access policy.

### The identity proxy must agree

With `TICO_AUTH_PROXY=cloudflare` (Cloudflare Access) or `aws-alb` (Cognito) the proxy authenticates
humans before Tico sees them. Adding a human or an allowed domain here does not change that
policy: also allow the same addresses in the Access policy or the Cognito user pool, or the human is
stopped before they reach the app.

## Invites

**Add** sends no email. **Invite** adds the person and sends the invite in one click. If delivery fails, the person
stays on the roster and the app reports the failure.
Owners and admins can also open an eligible person's row and choose **Send invite** or **Send invite again**.
The person gets "You're invited to Tico" from Tico's own sign-in mail, the same sender as sign-in codes (login@tico.dev), with the address
to sign in at. Never the company's connected mailbox, and nothing the sender typed goes in it.

Only an install that signs in with Tico accounts can send one (the built-in sign-in, `TICO_AUTH_PROXY=oidc`, whose issuer
names `tico_invite_endpoint` in its discovery; hosted installs do). The install asks the issuer with its own client id and
secret (`POST /oauth2/invite`, `backend/invites.py`), so the secret only ever goes to the issuer it already signs in with.
A rehearsal (`TICO_REHEARSAL=1`) sends no invites. When invite email is unavailable, the app offers **Add**.
The server limits invites to 3 a day per address and 50 a day per install. A sent invite is recorded
(`invites` in `GET /api/v2/access`, audit event `person.invited`), so the opened row offers **Send invite again**.
That record shows that mail was sent. The People list does not show whether an invite was accepted.
One click sends at most one email: a repeat of the same request (the page retrying a lost answer) never sends again,
and if Tico can't tell whether it went, it says so instead of sending; clicking again sends a new one.

## API

`POST /api/v2/access/humans/{id}/invite` (owners and admins) sends an invite ([above](#invites)); `POST /api/v2/access/humans/{id}/password` (owners and admins)
makes a Tico account for a teammate with an email address and sign-in allowed, where supported and outside rehearsal.
It returns the password once. The account signs in only at this install until the teammate uses **Forgot password?**
to verify their address and set their own password. If the password is lost, the teammate can use the same reset flow.
The sign-in issuer advertises `tico_accounts_endpoint` in discovery (`POST /oauth2/accounts`);
Tico uses the same client ID and secret as sign-in. The password stays out of the request cache, events, logs, and notifications.
The audit event `person.account_created` records only that the account was made.
`GET /api/v2/access` (owners and admins; it includes `home_domain`, `domain_sign_in` and `directory`, the saved sync
source), `POST /api/v2/access/humans`, `POST /api/v2/access/humans/{id}` (`role` owner only; `sign_in`, `create_bots`,
`add_people`, `left: false`), `PUT /api/v2/access/limits` (owners and admins), and owner only `PUT /api/v2/access/allow` (with
`expected_revision`), `POST /api/v2/access/owner` (with `expected_revision` and `confirm: true`), `POST /api/v2/access/owner/email`
(`email`, `confirm_email`, `expected_revision` and `confirm: true`; signed in as the owner, not with a token). Marking someone as left
uses `POST /api/v2/humans/{id}` with `left: true` (owner only); removing a left human with no history uses
`DELETE /api/v2/humans/{id}` (owner only; `removable` in `GET /api/v2/access` says whether the People tab offers it).

## Directory sync

Instead of adding humans one by one, the owner can sync them from the team's directory:
**Settings > People > Directory sync**. Pick one source under **People from**: Google Workspace or Microsoft Entra ID
(Tico reads the directory on a schedule) or SCIM (your identity provider pushes changes).

Everyone a sync adds joins the roster and **can sign in**, so scope it (group, organizational unit,
domain) to the humans who should use Tico.

### What a sync does

- Adds humans with name, email, title and manager (who they report to). Photos come from the
  same photo cache as the team chart: Workspace thumbnails and Entra profile photos are fetched
  for humans added or updated by a pull.
- Updates those fields for humans a sync created. The directory wins over hand edits to them.
- **Leavers are marked left, never deleted.** A suspended or archived Google user, a disabled Entra
  user, or (for a pull) someone who is no longer in scope is marked left: off the chart, API tokens
  and sessions ended, exactly as **Remove** on an active person's row does. If the directory turns them back on, a sync
  restores them, unless you marked them left by hand.
- **Never removes a human you added by hand**, and only fills blank fields on them (a title, a
  manager). Someone created by another source is treated the same way.
- **Never demotes or marks the owner as left**, even if the directory disables the owner's
  account. The preview lists them as protected.

### Preview, confirmation and the interval

For Google Workspace and Microsoft Entra ID, set the scope before the first sync. Read `GET /api/v2/directory`, then
send `PUT /api/v2/directory` with the same `source`, `interval_minutes` and `mass_leave_limit`, the current
`revision` as `expected_revision`, and the intended `filter`. Leave `credentials` out to keep the saved key. Empty
filters include everyone eligible in the directory.

Use `POST /api/v2/directory/preview` with an empty JSON object to check the people who would be added or restored
against the intended scope. If anyone outside that scope would gain access, correct the filters and preview again
before applying.

Every manual pull starts as a dry run. **Sync now** shows counts for people who would join, change, return or
leave, and lists the emails of people who would leave. Nothing changes until you press **Apply**. You must
tick a confirmation for the **first** sync, and for any sync that would mark **more than N humans as
left** (N is the "ask me first" number, default 10). The confirmation is for that exact list: if
the directory changes before you apply, Tico asks you to review again.

The interval (hourly, every 6 hours, daily, or off) runs the same pull in the background, but only
after the first sync was confirmed, and it applies only what needs no confirmation. A plan that
would exceed N leavers is held (audit event `directory.sync_held`, shown as "held for your
confirmation") until you press Sync now. Changing the source or the scope makes the next sync a
first sync again.

SCIM has no preview, because the identity provider decides each change. Creating the token and
selecting SCIM is the confirmation. The mass-leave guard applies as a rate limit: after N
deactivations in an hour, further ones get `429` with `Retry-After` and audit event
`directory.scim_guard` until the hour passes or you raise the limit.

### Audit events

`directory.configured`, `directory.scim_token_created`, `directory.person_added`,
`directory.person_updated`, `directory.person_left`, `directory.person_restored`,
`directory.synced` (one per sync, with counts and protected humans), `directory.sync_held`,
`directory.scim_guard`. Credentials never appear in an event. Actors are the owner for Sync now,
`directory` for the interval and `scim` for pushes.

### Google Workspace

Tico calls the Admin SDK Directory API `users.list` (and `groups.members.list` when you filter by
group) with read-only scopes. Google only lets an admin read users, so the service account acts as an
admin through domain-wide delegation. (Google's option of assigning an admin role directly to a
service account, with no delegation, is documented for the Groups APIs only, so it is not used for
users.)

1. In the [Google Cloud console](https://console.cloud.google.com), pick or create a project.
   **APIs & Services > Library**, search **Admin SDK API**, **Enable**.
2. **IAM & Admin > Service Accounts > Create service account.** It needs no Cloud roles. Open it,
   copy the **Unique ID** (a long number, the client ID), then **Keys > Add key > Create new key >
   JSON** and save the file. (If key creation is blocked, your organization policy
   `iam.disableServiceAccountKeyCreation` must allow it for this project.)
3. In the [Admin console](https://admin.google.com): **Security > Access and data control > API
   controls > Manage domain-wide delegation > Add new.** Enter the client ID and these OAuth
   scopes, comma-separated:
   `https://www.googleapis.com/auth/admin.directory.user.readonly`, and only if you will filter by
   group, `https://www.googleapis.com/auth/admin.directory.group.member.readonly`. **Authorize.**
4. Choose who Tico acts as. A dedicated admin user with a custom role limited to reading users
   (and groups) is better than a super admin: **Account > Admin roles > Create new role**, under
   Admin API privileges tick **Users > Read** (and **Groups > Read**), then assign it to that user.
5. In Tico, choose **Google Workspace** under **People from**, paste the JSON key, and enter that admin's email.
   Choose **Save key**. The key is stored encrypted and is never shown again.
6. [Set the directory scope and check the API preview](#preview-confirmation-and-the-interval) before choosing **Sync now**.
   Use `filter.groups` for group email addresses, `filter.org_units` for paths like `/Sales`, and `filter.domains` for
   email domains. Direct and nested group members and members in sub-units are included. When both groups and units
   are listed, either match is enough before applying the domain filter.
7. Open **Sync now**, compare the counts and leavers with the preview, and choose **Apply** once they match.

Suspended and archived users are leavers. Manager comes from the user's
`manager` relation.

### Microsoft Entra ID

Tico calls Microsoft Graph `GET /users` (with the manager expanded) using the client-credentials
flow, and `GET /groups/{id}/members/microsoft.graph.user` for a group filter.

1. In the [Entra admin center](https://entra.microsoft.com): **Entra ID > App registrations > New
   registration.** Name it, choose **Single tenant**, **Register.** Copy the **Application (client)
   ID** and **Directory (tenant) ID**.
2. **Certificates & secrets > New client secret.** Copy the secret **Value** now; it is shown once.
3. **API permissions > Add a permission > Microsoft Graph > Application permissions**, add
   **User.Read.All**, and **GroupMember.Read.All** only if you will filter by group. Then **Grant
   admin consent for your organization.**
4. In Tico, choose **Microsoft Entra ID** under **People from**. Enter the tenant, client ID and secret,
   then choose **Save key**.
5. [Set the directory scope and check the API preview](#preview-confirmation-and-the-interval) before choosing **Sync now**.
   Use `filter.groups` for group object IDs and `filter.domains` for email domains. A group filter includes its direct
   user members. Leave `filter.org_units` empty for Entra.
6. Open **Sync now**, compare the counts and leavers with the preview, and choose **Apply** once they match.

Disabled accounts (`accountEnabled: false`) are
leavers; guest users are ignored. The email is `mail`, or the user principal name when that is an
email address. Profile photos come from `/users/{id}/photo/$value`. Client secrets expire, so
note the date and create a new one before then.

### SCIM (Okta, Microsoft Entra provisioning, JumpCloud)

Select **SCIM**, choose **Make token** (shown once), and give the identity provider the **Address**
(`https://your-tico/scim/v2`) and the token as a bearer token. Tico implements SCIM 2.0 `Users`
(create, get, list with `filter=userName eq "..."`, `startIndex`/`count`, replace, patch,
delete), plus `ServiceProviderConfig`, `ResourceTypes` and `Schemas`. `Groups` is answered with an
empty list and refuses writes: turn group provisioning off. `userName` must be the human's email
address and cannot be changed; `active: false` marks them left; a `DELETE` does the same, never a
removal. A create for an email that already exists is `409`, as both vendors expect, and the
identity provider then looks the human up and updates them.

With `TICO_AUTH_PROXY=cloudflare` or `aws-alb`, the identity provider cannot sign in, so allow
`/scim/v2/*` through the proxy (a Cloudflare Access **Bypass** policy for that path, or an ALB
rule that skips Cognito for it). The bearer token is the only credential on that path.

**Okta:** **Applications > Browse App Catalog**, add **SCIM 2.0 Test App (Header Auth)**. On the
**Provisioning** tab choose **Configure API Integration**, tick **Enable API integration**, enter
the Base URL, set **Unique identifier field for users** to `userName`, tick **Push New Users** and
**Push Profile Updates**, and put the token in **Authorization** (if Tico answers 401, enter
`Bearer <token>`). **Test API Credentials**, **Save.** Under **To App**, enable **Create Users**,
**Update User Attributes** and **Deactivate Users.** Assign the humans or groups to sync. Do not
use **Push Groups.** Okta deactivates with `PATCH` and `active: false` and never sends `DELETE`.

**Microsoft Entra:** **Enterprise applications > New application > Create your own application**
("Integrate any other application you don't find in the gallery"). Open **Provisioning > Get
started**, set **Provisioning Mode** to **Automatic**, **Tenant URL** to the Base URL, **Secret
Token** to the token, **Test Connection** (it asks for a random user and expects an empty list),
then **Create.** In **Mappings**, open **Provision Microsoft Entra ID Groups** and set **Enabled**
to **No.** In **Provision Microsoft Entra ID Users**, keep `userName` (from the email or user
principal name, as an email address) as the matching attribute, keep `active`, `displayName`,
`title`, and add `manager` (to
`urn:ietf:params:scim:schemas:extension:enterprise:2.0:User:manager`) if you want the team chart.
**Users and groups:** assign who to provision (scope **Sync only assigned users and groups**),
then set **Provisioning Status** to **On.** Entra pushes changes about every 40 minutes.

### API

Owner only: `GET` and `PUT /api/v2/directory` (`PUT` takes `expected_revision`),
`POST /api/v2/directory/scim-token`, `POST /api/v2/directory/preview`,
`POST /api/v2/directory/sync` (`confirm` and `plan_hash` from the preview). Settings, one
encrypted credential per source (`directory_credentials`, sealed with the same key as the GitHub
App private key) and the last sync result are stored with the other access records.

On a local install, only the owner can sign in with the local token. Adding a human sends no email.
The roster records who will have access once [a domain and sign-in are configured](install.md#add-a-domain-and-sign-in-later).
