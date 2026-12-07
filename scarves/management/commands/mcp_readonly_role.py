"""Make (or refresh) the Postgres role the MCP endpoint reads through.

    PG_READONLY_USER=... PG_READONLY_PASSWORD=... python manage.py mcp_readonly_role

Run once after setting the two variables, and again after a migration adds a
table: a new table is not readable until it is granted, which fails in the
safe direction. Idempotent. The role is not something Railway manages or a
`pg_dump` carries, so a restore into a fresh database needs this run again.

The grants are the whole of what the connector can see: `SELECT` on the app's
own tables minus `mcp.HIDDEN_TABLES` and `mcp.HIDDEN_COLUMNS`, and nothing on Django's accounts or
sessions. Everything is revoked first, so shrinking the list takes effect.
"""
import os

from django.core.management.base import BaseCommand, CommandError
from django.db import connection

from scarves import mcp


class Command(BaseCommand):
    help = "Create or refresh the read-only Postgres role behind the MCP endpoint."

    def handle(self, *args, **options):
        user = os.environ.get("PG_READONLY_USER", "")
        password = os.environ.get("PG_READONLY_PASSWORD", "")
        if not user or not password:
            raise CommandError("Set PG_READONLY_USER and PG_READONLY_PASSWORD first.")
        quote = connection.ops.quote_name
        role = quote(user)
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", [user])
            verb = "ALTER" if cursor.fetchone() else "CREATE"
            cursor.execute(f"{verb} ROLE {role} WITH LOGIN PASSWORD %s NOSUPERUSER NOCREATEDB NOCREATEROLE", [password])
            cursor.execute(f"ALTER ROLE {role} SET default_transaction_read_only = on")
            cursor.execute(f"ALTER ROLE {role} SET statement_timeout = '20s'")
            cursor.execute(f"REVOKE ALL ON ALL TABLES IN SCHEMA public FROM {role}")
            cursor.execute(f"REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM {role}")
            cursor.execute(f"GRANT CONNECT ON DATABASE {quote(connection.settings_dict['NAME'])} TO {role}")
            cursor.execute(f"GRANT USAGE ON SCHEMA public TO {role}")
            tables = [
                name for name in connection.introspection.table_names(cursor)
                if name.startswith(mcp.GRANT_PREFIX) and name not in mcp.HIDDEN_TABLES
            ]
            for name in tables:
                held_back = mcp.HIDDEN_COLUMNS.get(name)
                if not held_back:
                    cursor.execute(f"GRANT SELECT ON {quote(name)} TO {role}")
                    continue
                columns = [
                    column.name for column in connection.introspection.get_table_description(cursor, name)
                    if column.name not in held_back
                ]
                cursor.execute(f"GRANT SELECT ({', '.join(quote(c) for c in columns)}) ON {quote(name)} TO {role}")
        hidden = ", ".join(sorted(mcp.HIDDEN_TABLES) + sorted(
            f"{table}.{column}" for table, columns in mcp.HIDDEN_COLUMNS.items() for column in columns
        ))
        self.stdout.write(self.style.SUCCESS(
            f"{user} can read {len(tables)} tables and write none. Not granted: {hidden}, and everything outside {mcp.GRANT_PREFIX}*."
        ))
