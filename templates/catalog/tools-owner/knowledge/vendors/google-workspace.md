# Google Workspace (Gmail, Calendar, Drive, admin)

Docs: https://developers.google.com/workspace/guides/create-credentials, https://developers.google.com/gmail/api/auth/scopes, https://developers.google.com/workspace/guides/configure-mcp-servers (checked 2026-11-16)

Tico has its own built-in Google mail and calendar connection (worktree `docs/mail.md`). Use it first: Library > Tools > Email (`/library/tools?tool=mailbox`).
- **Whole Workspace**: a Workspace admin clicks **Connect Workspace** on that page and follows its three steps: enter the domain; run the one Cloud Shell command it shows (makes a service account, turns on Gmail and Calendar, sends the key to Tico); then open **Allow in Google** > Admin console and authorize the client id and scopes Tico shows (domain-wide delegation). Or upload a key file made by hand.
- **Just their own mailbox**: one person clicks **Connect Google** on that page and signs in with Google. That button
  is there only once an OAuth app is set up (`oauth.configured` in `tico tool google`); before that an admin adds one
  with **Set up**.
- In chat, `tico message send <their id> "<line>" --show connect:google` puts the same live buttons in the chat.
- Tico asks only read scopes (`gmail.readonly`, `calendar.readonly`) unless an admin turns on Organize, Send or Change calendar.

## Credential (for a bot's own API use, outside the built-in connection)
- Where: Cloud Console > Google Auth platform > Clients > Create client (OAuth); or IAM & Admin > Service Accounts > Keys > Add key > JSON.
- Kinds: OAuth client + refresh token (acts as one person); service account (sees only files shared with its email, mail only through domain-wide delegation); IMAP/SMTP with an app password (needs 2-step verification).
- Read-only: scopes `gmail.readonly`, `calendar.readonly`, `drive.readonly`; `drive.file` limits Drive to files the app created or opened.
- Shape: OAuth (several fields) or service account JSON; IMAP/SMTP is user + app password.
- Variable: `GOOGLE_APPLICATION_CREDENTIALS` for the JSON; others by task.
- Expiry: refresh token until revoked (7 days if the consent screen is in Testing).

## Check
- `GET https://gmail.googleapis.com/gmail/v1/users/me/profile` needs a minted token. 401: token rejected. 403: scope missing, API disabled, or delegation not authorized.

## In Tico
- Route: built-in connection for mail and calendar; on computers for anything else.
- Settings (not keys): domain, mailbox address, user to impersonate.
- MCP: Gmail `https://gmailmcp.googleapis.com/mcp/v1`, Calendar `https://calendarmcp.googleapis.com/mcp/v1`, Drive `https://drivemcp.googleapis.com/mcp/v1` (GA; OAuth with your own Cloud project and an OAuth client with the **"Use this client for an AI-powered agent"** flag; catalog, not fetched). The Workspace AI Tools Addendum (enforced Feb 1, 2027) governs use of the MCP APIs. Whole Workspace DWD setup enables `gmailmcp.googleapis.com` and `calendarmcp.googleapis.com`; per-user Connect Google uses the AI-powered-agent OAuth client flag. `TICO_GOOGLE_MCP` (`auto` default, `on`, `off`) controls whether Tico uses them.

## Pitfalls
- `gmail.readonly` and `gmail.modify` are restricted scopes: public apps need verification and a security assessment. `gmail.send` is sensitive.
- Domain-wide delegation takes only scopes authorized by name, and changes can take up to 24 hours.
- Google answers `unauthorized_client` when the domain has no delegation for that key.
