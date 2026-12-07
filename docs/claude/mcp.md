# The MCP endpoint: somebody else's Claude, reading

`scarves/mcp.py`, `scarves/views/mcp.py`, `webhooks/mcp`,
`private/change-requests/`, `manage.py mcp_readonly_role`,
`docs/claude/reading-the-data.md`.

## Why it exists

Two people run this shop and one of them had every number. The session that
maintains this app can query production; the sister's Claude could not, so
her questions went through her brother or went unasked. The endpoint is a
Model Context Protocol server she adds to Claude as a custom connector — a
URL and a key — so her Claude can answer from live data.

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
- `mcp.HIDDEN_TABLES` (crew and hours) are never granted, and nothing outside
  `scarves_*` is — no accounts, no sessions.
- **The query tools never fall back to the default connection.** Without the
  two variables they refuse. A fallback would make a missing variable into
  write access for whoever holds the key.

## The key

`MCP_ACCESS_KEY`, sent as `Authorization: Bearer …`. Unset answers 404 to
everything, so a deploy that loses the variable fails shut. It lives under
`webhooks/` because it is machine-to-machine and guards itself, like Square's
signature; it carries no `@page_meta` and is on neither site map.

To take access away, change the variable. There is one key because there is
one other person; a second reader is the point at which this wants a table of
keys rather than a second variable.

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
*I've done it* or *Not doing it*, with an optional line back that her Claude
can read through `list_change_requests`.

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
