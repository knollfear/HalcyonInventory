# The MCP endpoint: somebody else's Claude, reading

`scarves/mcp.py`, `scarves/views/mcp.py`, `webhooks/mcp`,
`private/connector/`, `private/change-requests/`, `manage.py mcp_readonly_role`,
`docs/claude/reading-the-data.md`.

## Why it exists

Two people run this shop and one of them had every number. The session that
maintains this app can query production; the sister's Claude could not, so
her questions went through her brother or went unasked. The endpoint is a
Model Context Protocol server she adds to Claude as a custom connector — a
URL and a key of her own — so her Claude can answer from live data.

The two alternatives were considered and turned down:

- **A Railway login for her.** That is a shell in the live container and the
  database password, for a model with none of this repo's context.
- **A backup, a zip of the repo and Docker on her laptop.** Safe, and stale
  the moment anyone types in a count; and it is an install nobody wanted to
  maintain.

## It reads through a role that cannot write

Every query runs on the `readonly` database alias, which logs in as a
Postgres role granted `SELECT` on the app's tables and nothing else. **The
role is the guard.** Nothing parses the SQL to decide whether it is safe.

- `manage.py mcp_readonly_role` creates or refreshes the role from
  `PG_READONLY_USER` / `PG_READONLY_PASSWORD`. Railway does not manage it and
  a `pg_dump` does not carry it: after a restore into a new database, run the
  command again.
- **A new table is unreadable until the command is rerun.** That is the safe
  direction to fail in, and the symptom is the connector saying a table does
  not exist.
- **Only credentials are held back.** `mcp.HIDDEN_TABLES` is the connector
  keys; `mcp.HIDDEN_COLUMNS` is the crew PIN; and nothing outside
  `scarves_*` is granted — no accounts, no sessions. Everything else is
  readable, money and hours included. The user, 2026-12-06: the business is
  "an open book to her", and it is good for her to be able to look at hours.
  Crew and hours were hidden for the first few hours as a cautious default
  nobody had asked for. A table with a held-back column is granted column by
  column, so `SELECT *` on it is refused and the columns must be named.
- **The query tools never fall back to the default connection.** Without the
  two variables they refuse. A fallback would make a missing variable into
  write access for whoever holds the key.

## The key is a person's

Each connector key belongs to a Django account (`ConnectorKey`), sent as
`Authorization: Bearer …`. The owner makes it at `private/connector/`, which
also carries the address and the four setup steps, and replaces it there if
they think it has been seen. A request filed through the connector records
whose key filed it.

A shared key in an environment variable came first and lasted an afternoon:
it identified nobody, and taking one person's access away meant changing
everybody's.

- **Holding a key takes a permission, given by name.** `use_connector`
  ("Can connect their own Claude to the shop's data"), ticked on the user in
  the admin. This is the first place the app tells one signed-in person from
  another — every other staff page comes with the login — and the user asked
  for it here specifically (2026-12-06): a connector hands the whole of the
  data to a model on somebody's own account. It is checked when a key is
  made and again on every request, so unticking it switches the connector
  off without anybody remembering to delete the key. Superusers have it.
  Don't read this as the start of role-based access for the rest of the
  app; nothing else has asked for it.
- **Only a hash is stored; the key is shown once**, in the answer to the
  click that made it. The page shows the last four characters after that. A
  stored key would sit in a table beside the ones the connector may query —
  and `scarves_connectorkey` is in `HIDDEN_TABLES` as well.
- **Replacing switches the old key off at once.** There is no grace period,
  because the reason to rotate is that the old key is no longer trusted.
- **No key on file means nobody gets in**, and a deactivated account loses
  its connector with it.
- **A session cannot stand in for the key.** Claude's connector calls come
  from Anthropic's servers, not from the person's browser, so the Django
  login cookie is never on them. OAuth would let the login page be the gate;
  it was not worth an authorization server for two people.

It lives under `webhooks/` because it is machine-to-machine and guards
itself, like Square's signature; it carries no `@page_meta` and is on neither
site map.

## It ships the notes with the numbers

A SQL prompt with no context is how the 2026 clearance weekend reads as
Turquoise being a mid-table seller. `read_guide` serves
`docs/claude/reading-the-data.md` first — a table map and the traps — and
then `CLAUDE.md` and every file in this directory. `describe_table` prints
each model's docstring and field help text. **When a new trap is found, add
it to `reading-the-data.md`**; that file is written for her Claude, not for
whoever maintains the app.

## Writes are requests, and a person does them

The connector's one write is `request_change`: a sentence, and optionally a
reason, saved as a `ChangeRequest`. "Increase par of every Homespun colorway
to 15" is a complete request. `private/change-requests/` lists what is
waiting; a signed-in person makes the change wherever it belongs and presses
*I've done it* or *Not doing it*, with an optional reply that her Claude
can read through `list_change_requests`. The reply holds 2,000 characters
(`ChangeRequest.ANSWER_MAX`). It was 300, sized for "done" or "call me",
and the first request answered needed to list what had been left alone and
ask a question back.

**Do not add a button that applies a request.** A request structured enough
to apply is a write with a delay on it, and the page exists so that somebody
who knows the shop reads the sentence first. This is *the app advises, a
person decides* one step further out — here the advice comes from somebody
else's Claude, with less context than the app has.

Answered requests stay on the page. Both answers are records, and the
rejection will usually be a phone call anyway.

## The protocol, kept small

JSON-RPC over a single POST with a JSON body back: no sessions, no
server-sent stream (GET answers 405). Claude's connectors speak Streamable
HTTP, which allows exactly this, and it is what a sync gunicorn worker can
serve. Results are capped at 500 rows and about 100,000 characters, with a
note telling the caller to aggregate rather than page.
