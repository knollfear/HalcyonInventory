"""The MCP endpoint: it reads, it cannot write, and a write is a request."""
import json
import os
from unittest import mock

from django.contrib.auth.models import User
from django.core.management import call_command
from django.db import connection
from django.test import TestCase, override_settings
from django.urls import reverse

from scarves import mcp
from scarves.models import ChangeRequest

KEY = "test-key-not-a-secret"


@override_settings(MCP_ACCESS_KEY=KEY)
class McpEndpointTests(TestCase):
    def rpc(self, method, params=None, key=KEY, request_id=1):
        body = {"jsonrpc": "2.0", "method": method}
        if request_id is not None:
            body["id"] = request_id
        if params is not None:
            body["params"] = params
        headers = {"HTTP_AUTHORIZATION": f"Bearer {key}"} if key else {}
        return self.client.post(reverse("mcp_endpoint"), json.dumps(body), content_type="application/json", **headers)

    def call(self, name, arguments=None):
        response = self.rpc("tools/call", {"name": name, "arguments": arguments or {}})
        self.assertEqual(response.status_code, 200)
        result = response.json()["result"]
        return result["content"][0]["text"], result["isError"]

    def test_no_key_configured_means_closed_not_open(self):
        with override_settings(MCP_ACCESS_KEY=""):
            self.assertEqual(self.rpc("tools/list").status_code, 404)
            self.assertEqual(self.rpc("tools/list", key="").status_code, 404)

    def test_a_wrong_or_missing_key_is_turned_away(self):
        self.assertEqual(self.rpc("tools/list", key="nope").status_code, 401)
        self.assertEqual(self.rpc("tools/list", key="").status_code, 401)
        self.assertEqual(ChangeRequest.objects.count(), 0)

    def test_a_wrong_key_cannot_file_a_request(self):
        self.rpc("tools/call", {"name": "request_change", "arguments": {"text": "x"}}, key="nope")
        self.assertEqual(ChangeRequest.objects.count(), 0)

    def test_initialize_speaks_the_callers_version_and_offers_tools(self):
        result = self.rpc("initialize", {"protocolVersion": "2025-03-26", "capabilities": {}}).json()["result"]
        self.assertEqual(result["protocolVersion"], "2025-03-26")
        self.assertIn("tools", result["capabilities"])
        self.assertIn("read_guide", result["instructions"])
        unknown = self.rpc("initialize", {"protocolVersion": "1999-01-01"}).json()["result"]
        self.assertEqual(unknown["protocolVersion"], mcp.PROTOCOL_VERSIONS[0])

    def test_a_notification_gets_no_body(self):
        response = self.rpc("notifications/initialized", request_id=None)
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.content, b"")

    def test_get_offers_no_stream(self):
        response = self.client.get(reverse("mcp_endpoint"), HTTP_AUTHORIZATION=f"Bearer {KEY}")
        self.assertEqual(response.status_code, 405)

    def test_tools_are_listed_without_their_python(self):
        tools = self.rpc("tools/list").json()["result"]["tools"]
        self.assertEqual(
            {tool["name"] for tool in tools},
            {"read_guide", "list_tables", "describe_table", "query", "request_change", "list_change_requests"},
        )
        for tool in tools:
            self.assertNotIn("call", tool)
            self.assertEqual(tool["inputSchema"]["type"], "object")

    def test_unknown_method_and_bad_json(self):
        self.assertEqual(self.rpc("nope/nope").json()["error"]["code"], -32601)
        response = self.client.post(
            reverse("mcp_endpoint"), "{not json", content_type="application/json", HTTP_AUTHORIZATION=f"Bearer {KEY}",
        )
        self.assertEqual(response.status_code, 400)

    def test_queries_refuse_rather_than_use_the_writable_connection(self):
        """The tests have no `readonly` alias, which is the case that matters."""
        self.assertFalse(mcp.readonly_configured())
        for name, arguments in (("query", {"sql": "SELECT 1"}), ("list_tables", {}), ("describe_table", {"table": "scarves_recipe"})):
            text, failed = self.call(name, arguments)
            self.assertTrue(failed, name)
            self.assertIn("not configured", text)

    def test_the_start_guide_is_served_and_names_the_others(self):
        text, failed = self.call("read_guide", {"topic": "start"})
        self.assertFalse(failed)
        self.assertIn("scarves_saleline", text)
        self.assertIn("production", text)
        text, failed = self.call("read_guide", {"topic": "../../mysite/settings"})
        self.assertTrue(failed)

    def test_a_request_is_filed_and_can_be_read_back(self):
        text, failed = self.call("request_change", {"text": "Increase par of every Homespun colorway to 15", "reason": "sold out twice"})
        self.assertFalse(failed)
        change = ChangeRequest.objects.get()
        self.assertEqual(change.status, ChangeRequest.PENDING)
        self.assertIn(f"#{change.pk}", text)
        self.assertIn("Nothing has been changed", text)
        listing, _ = self.call("list_change_requests")
        self.assertIn("Increase par of every Homespun colorway to 15", listing)
        self.assertIn("Waiting", listing)

    def test_an_empty_request_is_not_filed(self):
        _, failed = self.call("request_change", {"text": "   "})
        self.assertTrue(failed)
        self.assertEqual(ChangeRequest.objects.count(), 0)


@override_settings(MCP_ACCESS_KEY=KEY)
class McpQueryShapeTests(TestCase):
    """What the read tools return, run on the test connection for the shape only."""

    def setUp(self):
        patcher = mock.patch.object(mcp, "READONLY_ALIAS", "default")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_rows_come_back_with_their_columns(self):
        ChangeRequest.objects.create(text="one")
        text = mcp.tool_query("SELECT text, status FROM scarves_changerequest")
        self.assertIn('["text", "status"]', text)
        self.assertIn('["one", "pending"]', text)
        self.assertIn("1 row.", text)

    def test_a_long_result_says_it_was_cut_off(self):
        text = mcp.tool_query(f"SELECT generate_series(1, {mcp.MAX_ROWS + 50})")
        self.assertIn("cut off", text)
        self.assertEqual(text.count("\n[") , mcp.MAX_ROWS)

    def test_a_bad_query_is_an_answer_not_a_crash(self):
        with self.assertRaises(mcp.ToolError):
            mcp.tool_query("SELECT * FROM no_such_table")
        self.assertIn("1 row.", mcp.tool_query("SELECT 1"))

    def test_describe_table_carries_the_models_own_words(self):
        text = mcp.tool_describe_table("scarves_changerequest")
        self.assertIn("waiting on a person", text)
        self.assertIn("in the asker's words", text)
        self.assertIn("'pending'", text)
        with self.assertRaises(mcp.ToolError):
            mcp.tool_describe_table("nope")

    def test_list_tables_names_the_sales_ledger(self):
        self.assertIn("scarves_saleline", mcp.tool_list_tables())


class ReadonlyRoleTests(TestCase):
    """The grants are the guard, so they are what is checked."""

    ROLE = "mcp_test_reader"

    def privilege(self, table, kind):
        with connection.cursor() as cursor:
            cursor.execute("SELECT has_table_privilege(%s, %s, %s)", [self.ROLE, table, kind])
            return cursor.fetchone()[0]

    def test_the_role_reads_the_app_and_writes_nothing(self):
        with mock.patch.dict(os.environ, {"PG_READONLY_USER": self.ROLE, "PG_READONLY_PASSWORD": "pw-for-test"}):
            call_command("mcp_readonly_role", verbosity=0)
            call_command("mcp_readonly_role", verbosity=0)  # idempotent
        self.assertTrue(self.privilege("scarves_saleline", "SELECT"))
        self.assertTrue(self.privilege("scarves_changerequest", "SELECT"))
        for kind in ("INSERT", "UPDATE", "DELETE", "TRUNCATE"):
            self.assertFalse(self.privilege("scarves_finishedproduct", kind), kind)
            self.assertFalse(self.privilege("scarves_changerequest", kind), kind)
        for hidden in sorted(mcp.HIDDEN_TABLES) + ["auth_user", "django_session"]:
            self.assertFalse(self.privilege(hidden, "SELECT"), hidden)
        with connection.cursor() as cursor:
            cursor.execute("SELECT rolsuper, rolcreatedb, rolcreaterole FROM pg_roles WHERE rolname = %s", [self.ROLE])
            self.assertEqual(cursor.fetchone(), (False, False, False))

    def test_hidden_tables_are_real_tables(self):
        """A typo in the list would hide nothing and say nothing."""
        with connection.cursor() as cursor:
            names = set(connection.introspection.table_names(cursor))
        self.assertTrue(mcp.HIDDEN_TABLES <= names, mcp.HIDDEN_TABLES - names)


class ChangeRequestPageTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("reader", password="pw")
        self.change = ChangeRequest.objects.create(text="Raise Cabernet par to 20", reason="one skein left")

    def test_the_page_is_staff_only_and_shows_what_is_waiting(self):
        self.assertEqual(self.client.get(reverse("change_requests")).status_code, 302)
        self.client.force_login(self.user)
        response = self.client.get(reverse("change_requests"))
        self.assertContains(response, "Raise Cabernet par to 20")
        self.assertContains(response, "one skein left")

    def test_answering_records_who_and_changes_nothing_else(self):
        url = reverse("change_request_answer", args=[self.change.pk])
        self.assertEqual(self.client.post(url, {"verdict": "done"}).status_code, 302)
        self.change.refresh_from_db()
        self.assertEqual(self.change.status, ChangeRequest.PENDING)  # anonymous: turned away

        self.client.force_login(self.user)
        self.client.post(url, {"verdict": "rejected", "answer": "Calling you about this"})
        self.change.refresh_from_db()
        self.assertEqual(self.change.status, ChangeRequest.REJECTED)
        self.assertEqual(self.change.resolved_by, self.user)
        self.assertEqual(self.change.answer, "Calling you about this")
        self.assertContains(self.client.get(reverse("change_requests")), "Not doing it")

        self.client.post(url, {"verdict": "reopen"})
        self.change.refresh_from_db()
        self.assertEqual(self.change.status, ChangeRequest.PENDING)
        self.assertIsNone(self.change.resolved_by)

    def test_an_unknown_verdict_changes_nothing(self):
        self.client.force_login(self.user)
        self.client.post(reverse("change_request_answer", args=[self.change.pk]), {"verdict": "apply"})
        self.change.refresh_from_db()
        self.assertEqual(self.change.status, ChangeRequest.PENDING)
