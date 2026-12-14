# mail-mcp

An MCP server that gives a Claude custom connector access to an iCloud Mail
mailbox over IMAP. It is built for one person whose many addresses and custom
domains all deliver into the same iCloud mailbox, and who wants Claude to help
triage a pile of unread mail.

- **Which address received it.** Every message reports `received_by`: which of
  your addresses it was sent to (from To, then Cc, then the delivery headers),
  and `delivered_via` when it arrived through a forward. Listings and bulk
  actions can filter on it by full address, domain or local part.
- **Bulk triage.** A cheap overview of unread mail grouped by receiving
  address, sender or sender domain; compact, paged summaries; batch reading of
  up to 50 messages; and "mark everything matching this filter as read", which
  is a dry run until you confirm.
- **Safe by default.** Reading never marks mail read. Nothing is ever sent or
  permanently deleted: replies are saved as drafts, and "delete" means moving
  to Deleted Messages. `READ_ONLY=true` removes every tool that changes the
  mailbox.

Calendar (CalDAV) support is planned and will reuse the same iCloud account
settings.

## Tools

| tool | what it does |
|---|---|
| `unread_overview` | Counts unread mail in a folder grouped by receiving address, sender or sender domain, with bulk counts, date range and sample subjects. |
| `list_messages` | Compact summaries, newest first, filtered by receiving address, sender, subject, text, dates, flagged or bulk. Paged with a cursor. |
| `read_messages` | Full text of up to 50 messages (HTML converted to text), recipients and attachment names. |
| `get_thread` | The conversation a message belongs to, across Inbox, Archive and Sent. |
| `list_folders` | Every folder with its role and unread count. Start here, since rules may file mail outside the inbox. |
| `list_my_addresses` | The addresses and domains counted as yours. |
| `mark_read`, `mark_unread`, `set_flagged` | By message uid. |
| `mark_read_matching` | Marks every unread message matching a filter as read. Dry run by default; refuses with no filter or over a cap. |
| `move_messages` | To a folder or a role (`archive`, `trash`, `junk`, `inbox`). Never creates folders. |
| `create_draft` | Saves a new message or a correctly threaded reply in Drafts, from one of your addresses. Never sends. |

The last five are not registered when `READ_ONLY=true`.

## How access is protected

There are two separate locks.

1. **Who may use the connector.** The endpoint is public (a Claude custom
   connector has to reach it), so the server runs its own OAuth sign-in with
   Google or GitHub through FastMCP's OAuth proxy, and then refuses every
   account that is not on `ALLOWED_EMAILS` (a verified Google email) or
   `ALLOWED_GITHUB_LOGINS`. The server refuses to start with an empty
   allowlist. The sign-in only asks for your identity (`openid email`), never
   access to anything in that account.
2. **The mailbox itself.** The server signs in to iCloud with an
   app-specific password. It lives only in the server's environment, and you
   can revoke it at any time from your Apple Account page without touching
   your main password.

Other details:

- `/health` and `/privacy` are open (an OAuth consent screen links to the
  privacy page). `/mcp` without a valid session returns 401.
- No request log: OAuth callbacks carry one-time codes in the query string.
  `httpx` logs at WARNING because at INFO it logs request URLs.
- Unexpected errors reach the client as a generic message rather than a
  traceback that could include mail content.
- Mail is fetched when a tool asks for it. Only headers and short previews are
  cached, in memory, and lost on restart.
- Do not put an access-control proxy such as Cloudflare Access in front of the
  server: it breaks the connector's OAuth discovery.

## Configuration

Copy `.env.example` to `.env` and fill it in. It documents every setting.

**iCloud app-specific password:** sign in at account.apple.com, open Sign-In
and Security, then App-Specific Passwords, and create one for this server.
`ICLOUD_USERNAME` is your Apple Account email or your @icloud.com address. The
same password will work for CalDAV later.

**Your addresses:** list exact addresses (including accounts that forward into
this mailbox) in `MY_ADDRESSES`, and whole domains in `MY_DOMAINS`. Domains
match exactly, so a subdomain must be listed on its own.

**Sign-in client (Google):** in Google Cloud Console, create an OAuth client
of type *Web application* with the redirect URI `<BASE_URL>/auth/callback`.
Set the consent screen to *In production*. With only the `openid` and `email`
scopes it needs no verification. Put the client id and secret in
`OAUTH_CLIENT_ID` and `OAUTH_CLIENT_SECRET`.

**Sign-in client (GitHub):** create an OAuth App with the callback URL
`<BASE_URL>/auth/callback`, set `AUTH_PROVIDER=github` and
`ALLOWED_GITHUB_LOGINS`.

`JWT_SIGNING_KEY` keeps connector sessions valid across restarts:

```bash
python -c "import secrets; print(secrets.token_urlsafe(48))"
```

## Running locally

```bash
python -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m mail_mcp.server
```

With `AUTH_PROVIDER=none` and `BASE_URL=http://localhost:45620` the server
runs without sign-in, which it allows only on a localhost URL.

## Tests

```bash
.venv/bin/python -m pytest
```

The integration tests run against a throwaway local IMAP server and are
skipped when none is running. They refuse to run against iCloud.

```bash
docker run -d --name greenmail -p 3143:3143 -p 3025:3025 \
  -e GREENMAIL_OPTS="-Dgreenmail.setup.test.all -Dgreenmail.hostname=0.0.0.0 -Dgreenmail.auth.disabled" \
  greenmail/standalone:2.1.2
```

## Deploying

`Dockerfile` builds the server; `deploy/docker-compose.yml` runs it beside a
`cloudflared` container on a private Docker network, so nothing is published
on the host and the public URL reaches the server only through a Cloudflare
Tunnel. Both containers run with a read-only root filesystem, no capabilities
and `no-new-privileges`; the server runs as a service account of its own,
because it holds a password for the whole mailbox.

The compose file takes every host-specific value (stack directory, account,
addresses, port) from `deploy/.env`, which is not committed. In outline:

1. Make a service account and a stack directory holding a `data/`
   subdirectory owned by that account.
2. Copy `.env.example` to `<STACK_DIR>/<STACK_NAME>.env` (mode 600) and fill
   it in.
3. Create a locally managed Cloudflare Tunnel, route your hostname to it, and
   put its credentials at `<STACK_DIR>/tunnel.json` (owned by uid 65532, mode
   400). Copy `deploy/cloudflared.example.yml` to `<STACK_DIR>/cloudflared.yml`
   and fill it in.
4. Copy `deploy/compose.env.example` to `deploy/.env` and fill it in.
5. `cd deploy && docker compose up -d --build`, then check
   `https://<your hostname>/health`.
6. In Claude, add a custom connector with the URL `<BASE_URL>/mcp` and sign in.

The pinned container addresses let a host firewall limit the tunnel container
to the server's port and the internet, and the server to the internet only.

## Limits

- The overview counts at most 10,000 messages per call and says so when it
  stops early; narrow it with `since`.
- Message previews use partial fetches. If a server rejects them, the server
  fetches the whole text part instead, which is slower but correct.
- Moving needs the IMAP `MOVE` or `UIDPLUS` extension (iCloud has them); the
  server refuses rather than fall back to an unsafe expunge.
