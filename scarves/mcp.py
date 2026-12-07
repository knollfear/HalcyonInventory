"""A read-only window onto the data for somebody else's Claude.

The shop has two people and one of them had all the numbers: this session can
reach the database, the sister's Claude could not. This is the door for hers —
a Model Context Protocol server she adds to Claude as a custom connector, by
URL and a key of her own (`ConnectorKey`, made at `private/connector/`). See `docs/claude/mcp.md` for the reasoning; the rules that
matter are repeated here because breaking one is silent.

**It cannot write, and that is the database's promise rather than this
module's.** Every query runs on the `readonly` connection, which logs in as a
Postgres role granted `SELECT` and nothing else (`manage.py mcp_readonly_role`
makes it). Nothing here parses SQL to decide whether it is safe — a filter
that reads a query and guesses is exactly the kind of guard that is right
until the day it matters. The role is the guard. So:

- **Never fall back to the default connection.** If `readonly` is not
  configured the query tools say so and run nothing. A fallback would turn a
  missing environment variable into write access for whoever holds the key.
- **What she cannot see is a grant that was not made**, not a list checked
  here. `HIDDEN_TABLES` and `HIDDEN_COLUMNS` feed the command that writes
  the grants; the database refuses the rest on its own. They hold
  credentials only — the keys and the crew PIN. The business itself, hours
  and money included, is an open book to whoever holds a key.
- **The one write is a request, and it is not a query.** `request_change`
  inserts a sentence into `ChangeRequest` for a person to read at
  `private/change-requests/`. Nothing the caller sends reaches any other
  statement, and nothing on that page applies a request — a person does the
  change by hand and says so. A request a button could apply would be a
  write with a delay on it.

**It ships the notes as well as the numbers.** A fresh Claude with a SQL
prompt and no context reads the last three days of the 2026 season as
Turquoise selling well — it was the clearance. `read_guide` serves
`CLAUDE.md` and `docs/claude/` so the reasoning travels with the data, and
`describe_table` prints each model's docstring and help text beside its
columns, because that is where this app keeps what a column means.

The protocol half is deliberately the smallest thing that works: JSON-RPC over
one POST, a JSON body back, no sessions and no streams. Claude's connectors
speak Streamable HTTP, which allows exactly that, and it is what a sync
gunicorn worker can serve without holding a connection open.
"""
from __future__ import annotations

import datetime
import decimal
import json
from pathlib import Path

from django.apps import apps
from django.conf import settings
from django.db import DatabaseError, connections, transaction

#: The connection every query runs on. Defined in settings only when the
#: read-only role's credentials are in the environment.
READONLY_ALIAS = "readonly"

#: Tables the read-only role is never granted: the connector keys
#: themselves. Django's own accounts and sessions are outside `GRANT_PREFIX`
#: and never granted either. Everything else in the app is readable — the
#: business is an open book to the people who hold a key, hours included.
#: This is read by `mcp_readonly_role`; changing it changes nothing until that
#: command is run again.
HIDDEN_TABLES = frozenset({
    "scarves_connectorkey",
})

#: Columns left out of an otherwise readable table. Crew and their hours are
#: readable; the PIN that guards the hours form is a credential, not a
#: record. A table listed here is granted column by column, so `SELECT *` on
#: it is refused and the columns have to be named — `describe_table` lists
#: the ones that can be.
HIDDEN_COLUMNS = {
    "scarves_employee": frozenset({"pin"}),
}

#: Only the app's own tables are ever granted — never `auth_user`, sessions
#: or the admin log.
GRANT_PREFIX = "scarves_"

MAX_ROWS = 500
MAX_CHARS = 100_000

PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
SERVER_INFO = {"name": "scarves-data", "version": "1.0.0"}

INSTRUCTIONS = (
    "Read-only access to the scarf and yarn shop's live database: sales, "
    "stock, production, recipes and the faire calendar. Nothing here can "
    "change data. Call read_guide with topic 'start' before the first query — "
    "it explains the tables and the traps (for example, clearance sales at "
    "the end of the season that look like demand). Use list_tables and "
    "describe_table to find columns, then query with PostgreSQL SELECT "
    "statements. To have something changed, use request_change: it files a "
    "written request that a person reviews and carries out by hand."
)

DOCS_DIR = Path(settings.BASE_DIR) / "docs" / "claude"
START_GUIDE = "reading-the-data"


class ToolError(Exception):
    """A failure the caller's Claude should read and can act on."""


def readonly_configured():
    return READONLY_ALIAS in settings.DATABASES


def _cursor():
    if not readonly_configured():
        raise ToolError(
            "The read-only database login is not configured on this server, "
            "so no query was run."
        )
    return connections[READONLY_ALIAS].cursor()


def _plain(value):
    if isinstance(value, decimal.Decimal):
        return float(value) if value % 1 else int(value)
    if isinstance(value, (datetime.datetime, datetime.date, datetime.time)):
        return value.isoformat()
    if isinstance(value, (bytes, memoryview)):
        return "<binary>"
    if isinstance(value, (dict, list, str, int, float, bool)) or value is None:
        return value
    return str(value)


# --- tools -----------------------------------------------------------------

def tool_query(sql):
    sql = (sql or "").strip()
    if not sql:
        raise ToolError("No SQL was given.")
    if not readonly_configured():
        _cursor()  # raises the "not configured" refusal
    try:
        # In a transaction of its own so a refused statement leaves the
        # connection clean for the next call.
        with transaction.atomic(using=READONLY_ALIAS), connections[READONLY_ALIAS].cursor() as cursor:
            cursor.execute(sql)
            if cursor.description is None:
                return "The statement returned no rows."
            columns = [column[0] for column in cursor.description]
            rows = cursor.fetchmany(MAX_ROWS + 1)
    except DatabaseError as error:  # the database's own message is the useful one
        raise ToolError(f"The database refused the query: {error}".strip())
    truncated = len(rows) > MAX_ROWS
    rows = rows[:MAX_ROWS]
    lines = [json.dumps(columns)]
    size = len(lines[0])
    shown = 0
    for row in rows:
        line = json.dumps([_plain(value) for value in row], default=str)
        if size + len(line) > MAX_CHARS:
            truncated = True
            break
        lines.append(line)
        size += len(line) + 1
        shown += 1
    note = f"{shown} row{'' if shown == 1 else 's'}."
    if truncated:
        note = (
            f"Showing the first {shown} rows only — the result was cut off. "
            "Aggregate in SQL (GROUP BY, COUNT, SUM) or add a LIMIT and a "
            "narrower WHERE rather than reading rows one page at a time."
        )
    return "\n".join(lines) + "\n\n" + note + " First line is the column names; each line after is one row."


def _models_by_table():
    return {model._meta.db_table: model for model in apps.get_models()}


def tool_list_tables():
    with _cursor() as cursor:
        cursor.execute(
            """
            SELECT c.relname, c.reltuples::bigint
            FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = 'public' AND c.relkind = 'r'
              AND has_any_column_privilege(c.oid, 'SELECT')
            ORDER BY c.relname
            """
        )
        rows = cursor.fetchall()
    models = _models_by_table()
    lines = []
    for name, estimate in rows:
        model = models.get(name)
        summary = ""
        if model is not None and model.__doc__:
            summary = model.__doc__.strip().splitlines()[0]
        lines.append(f"{name}  (~{max(estimate, 0)} rows)  {summary}".rstrip())
    if not lines:
        return "No tables are readable with this login."
    return "\n".join(lines) + "\n\nCall describe_table for a table's columns and what they mean."


def tool_describe_table(table):
    table = (table or "").strip()
    with _cursor() as cursor:
        cursor.execute(
            """
            SELECT column_name, data_type, is_nullable
            FROM information_schema.columns
            WHERE table_schema = 'public' AND table_name = %s
            ORDER BY ordinal_position
            """,
            [table],
        )
        columns = cursor.fetchall()
    if not columns:
        raise ToolError(
            f"No readable table is called “{table}”. Call list_tables for the names."
        )
    model = _models_by_table().get(table)
    fields = {}
    if model is not None:
        for field in model._meta.get_fields():
            column = getattr(field, "column", None)
            if column:
                fields[column] = field
    out = [f"Table {table}"]
    if model is not None and model.__doc__:
        out += ["", model.__doc__.strip()]
    if table in HIDDEN_COLUMNS:
        out += ["", "Some columns of this table are not readable, so SELECT * is refused: name the columns below."]
    out += ["", "Columns:"]
    for name, data_type, nullable in columns:
        line = f"- {name} ({data_type}{', nullable' if nullable == 'YES' else ''})"
        field = fields.get(name)
        if field is not None:
            related = getattr(field, "related_model", None)
            if related is not None:
                line += f" → {related._meta.db_table}.id"
            choices = getattr(field, "choices", None)
            if choices:
                line += " one of: " + ", ".join(repr(value) for value, _ in choices)
            help_text = str(getattr(field, "help_text", "") or "").strip()
            if help_text:
                line += f"\n    {' '.join(help_text.split())}"
        out.append(line)
    return "\n".join(out)


def guide_topics():
    topics = {"project": Path(settings.BASE_DIR) / "CLAUDE.md"}
    if DOCS_DIR.is_dir():
        for path in sorted(DOCS_DIR.glob("*.md")):
            topics[path.stem] = path
    if START_GUIDE in topics:
        topics["start"] = topics.pop(START_GUIDE)
    return topics


def tool_read_guide(topic="start"):
    topics = guide_topics()
    topic = (topic or "start").strip().lower()
    path = topics.get(topic)
    if path is None or not path.is_file():
        raise ToolError(
            f"No guide is called “{topic}”. The topics are: {', '.join(sorted(topics))}."
        )
    text = path.read_text(encoding="utf-8")
    if topic == "start":
        others = ", ".join(sorted(name for name in topics if name != "start"))
        text += f"\n\n---\nOther guides (call read_guide with one of): {others}.\n"
    return text


def tool_request_change(text, reason="", user=None):
    """File a request. The one row this endpoint ever writes.

    It goes through the app's own connection, not the read-only one, and it
    is an insert of two strings into one table — there is no path from what
    the caller sends to any other statement.
    """
    from .models import ChangeRequest

    text = (text or "").strip()
    if not text:
        raise ToolError("Say what should change.")
    change = ChangeRequest.objects.create(
        text=text[:4000], reason=(reason or "").strip()[:4000], requested_by=user,
    )
    return (
        f"Filed as request #{change.pk}. Nothing has been changed: a person "
        "reads the request and makes the change by hand, or decides not to. "
        "Call list_change_requests later to see the answer."
    )


def tool_list_change_requests():
    from .models import ChangeRequest

    rows = list(ChangeRequest.objects.order_by("-created_at")[:50])
    if not rows:
        return "No change requests have been filed."
    out = []
    for change in rows:
        line = f"#{change.pk} · {change.created_at:%d %b %Y} · {change.get_status_display()}"
        if change.resolved_at:
            line += f" on {change.resolved_at:%d %b %Y}"
        line += f"\n  Asked: {change.text}"
        if change.answer:
            line += f"\n  Answer: {change.answer}"
        out.append(line)
    return "\n\n".join(out)


TOOLS = [
    {
        "name": "read_guide",
        "description": (
            "Read the shop's own notes on what the data means. Call with topic "
            "'start' before the first query: it maps the tables and lists the "
            "traps. Other topics go deeper on one area (for example "
            "'sales-ledger', 'production', 'stock'); 'project' is the overall guide."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"topic": {"type": "string", "description": "A guide name; 'start' if unsure."}},
        },
        "annotations": {"readOnlyHint": True},
        "call": lambda args, user=None: tool_read_guide(args.get("topic", "start")),
    },
    {
        "name": "list_tables",
        "description": "List the database tables that can be read, with a rough row count and a one-line summary of each.",
        "inputSchema": {"type": "object", "properties": {}},
        "annotations": {"readOnlyHint": True},
        "call": lambda args, user=None: tool_list_tables(),
    },
    {
        "name": "describe_table",
        "description": "Show one table's columns, what each means, and which other table a column points at.",
        "inputSchema": {
            "type": "object",
            "properties": {"table": {"type": "string", "description": "A table name from list_tables."}},
            "required": ["table"],
        },
        "annotations": {"readOnlyHint": True},
        "call": lambda args, user=None: tool_describe_table(args.get("table", "")),
    },
    {
        "name": "query",
        "description": (
            "Run one PostgreSQL SELECT against the live database and get the rows back. "
            "The login is read-only: nothing can be changed, and a statement that tries is refused. "
            f"At most {MAX_ROWS} rows come back, so aggregate in SQL."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"sql": {"type": "string", "description": "A PostgreSQL SELECT statement."}},
            "required": ["sql"],
        },
        "annotations": {"readOnlyHint": True},
        "call": lambda args, user=None: tool_query(args.get("sql", "")),
    },
    {
        "name": "request_change",
        "description": (
            "Ask for something in the shop's data to be changed. This connector cannot change "
            "anything itself; this files the request, in plain words, for a person to review and "
            "carry out by hand. Say exactly what should change, e.g. 'Increase par of every "
            "Homespun colorway to 15'. Only file a request the person you are talking with has asked for."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "What should change, specific enough to do by hand."},
                "reason": {"type": "string", "description": "Why: the numbers or reasoning behind it."},
            },
            "required": ["text"],
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False},
        "call": lambda args, user=None: tool_request_change(args.get("text", ""), args.get("reason", ""), user),
    },
    {
        "name": "list_change_requests",
        "description": "List the change requests filed so far and whether each is waiting, done or declined.",
        "inputSchema": {"type": "object", "properties": {}},
        "annotations": {"readOnlyHint": True},
        "call": lambda args, user=None: tool_list_change_requests(),
    },
]
_TOOLS_BY_NAME = {tool["name"]: tool for tool in TOOLS}


# --- protocol --------------------------------------------------------------

def _result(request_id, result):
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _error(request_id, code, message):
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def handle_message(message, user=None):
    """Answer one JSON-RPC message. Returns `None` for a notification.

    `user` is whose key the request carried; a filed request is theirs.
    """
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
        return _error(None, -32600, "Not a JSON-RPC 2.0 message.")
    method = message.get("method")
    if "id" not in message:
        return None  # a notification, or a response to something we never asked
    request_id = message["id"]
    params = message.get("params") or {}

    if method == "initialize":
        asked = params.get("protocolVersion")
        version = asked if asked in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0]
        return _result(request_id, {
            "protocolVersion": version,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": SERVER_INFO,
            "instructions": INSTRUCTIONS,
        })
    if method == "ping":
        return _result(request_id, {})
    if method == "tools/list":
        return _result(request_id, {
            "tools": [{key: value for key, value in tool.items() if key != "call"} for tool in TOOLS],
        })
    if method == "tools/call":
        tool = _TOOLS_BY_NAME.get(params.get("name"))
        if tool is None:
            return _error(request_id, -32602, f"Unknown tool: {params.get('name')}")
        arguments = params.get("arguments") or {}
        try:
            text = tool["call"](arguments, user)
            failed = False
        except ToolError as error:
            text, failed = str(error), True
        return _result(request_id, {"content": [{"type": "text", "text": text}], "isError": failed})
    return _error(request_id, -32601, f"Method not found: {method}")


def handle_body(body, user=None):
    """Answer a request body. Returns `(payload, status)`; payload `None` means no body."""
    try:
        message = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        return _error(None, -32700, "The body is not JSON."), 400
    if isinstance(message, list):
        answers = [answer for answer in (handle_message(item, user) for item in message) if answer is not None]
        return (answers, 200) if answers else (None, 202)
    answer = handle_message(message, user)
    return (answer, 200) if answer is not None else (None, 202)
