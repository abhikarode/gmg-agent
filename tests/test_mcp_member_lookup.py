"""Synthetic, in-process tests for protected directory search."""

from datetime import datetime, timezone
from inspect import signature
import json
from time import time
import unittest
from unittest.mock import Mock

from starlette.testclient import TestClient

from gmg_mcp.authorization import ISSUER, READ_SCOPE, RESOURCE, TokenRecord, create_protected_app
from gmg_mcp.usage import PartnerUsage

LOOKUP = "gmg_find_member"
SUBJECT = "directory-example-member"
SAM = {"name": "Sam Example", "visible_to_members": True}
SAM_CARD = {"name": "Sam Example", "role": "", "organization": "", "location": ""}


class DirectoryClient:
    def client(self, directory, *, active=True, kind="member", usage=None):
        self.assertIn("directory", signature(create_protected_app).parameters)
        self.roster = {SUBJECT: active}
        scopes = (READ_SCOPE, "gmg:member:read", "gmg:partner:read")
        record = TokenRecord(ISSUER, RESOURCE, int(time()) + 300, scopes, SUBJECT, kind)
        app = create_protected_app(
            {"synthetic-example": record}.get,
            roster=self.roster, directory=directory, usage=usage,
        )
        return TestClient(app, base_url="http://127.0.0.1:8766")

    def rpc(self, client, method, params):
        response = client.post("/mcp", json={
            "jsonrpc": "2.0", "method": method, "params": params, "id": 1,
        }, headers={
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": "2025-11-25",
            "Authorization": "Bearer synthetic-example",
        })
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn("result", response.json(), response.text)
        return response.json()["result"]

    def names(self, client):
        return [tool["name"] for tool in self.rpc(client, "tools/list", {})["tools"]]

    def call(self, client, arguments, tool=LOOKUP):
        return self.rpc(client, "tools/call", {"name": tool, "arguments": arguments})

    def assert_error(self, result, code):
        self.assertEqual(result, {"isError": True, "content": [{"type": "text", "text": code}]})

    def assert_cards(self, result, expected, *, total=None, page=1, located=False):
        self.assertIs(result["isError"], False)
        total = len(expected) if total is None else total
        payload = {"ranking": "directory", "members": [{"source": "GMG website", **card} for card in expected],
                   "total": total, "page": page, "page_size": 10, "next_page": page+1 if page*10 < total else None}
        if payload["next_page"]:
            payload["pagination"] = (f"If the page argument is unavailable, append ' [page {page + 1}]' "
                                     "to the original need and keep the same filters.")
        if located:
            payload["coverage"] = "Only profiles with a matching recorded location are included. Contacts without locations are excluded."
        self.assertEqual(result["structuredContent"], payload)
        (item,) = result["content"]
        self.assertEqual(item["type"], "text")
        self.assertEqual(json.loads(item["text"]), payload)


class MemberLookupTest(DirectoryClient, unittest.TestCase):
    def test_discovery_and_full_name_only(self):
        with self.client(lambda: [SAM, {**SAM, "name": "Sam Example Jr"}]) as client:
            self.assertIn("gmg_member_fixture", self.names(client))
            self.assertIn(LOOKUP, self.names(client))
            self.assert_cards(self.call(client, {"name": "  SAM   example  "}), [SAM_CARD])
            for name in ("Sam", "Unknown Example"):
                self.assert_cards(self.call(client, {"name": name}), [])

    def test_validation_precedes_directory_read(self):
        reader = Mock(return_value=[])
        with self.client(reader) as client:
            for args in ({}, {"name": " "}, {"name": "x" * 121}, {"name": None},
                         {"name": 1}, {"name": []}, {"name": "Sam", "subject": SUBJECT}):
                with self.subTest(args=args):
                    self.assert_error(self.call(client, args), "INVALID_ARGUMENTS")
            reader.assert_not_called()
            self.assert_cards(self.call(client, {"name": "  " + "x" * 120 + " "}), [])
            reader.assert_called_once_with()

    def test_stable_bounded_projection(self):
        rows = [
            {**SAM, "unique_profile_id": "secret", "primary_email": "sam@example.org",
             "phone": "555-555-0123", "_gmg_member_expertise": ["private"],
             "work_experiences": [{"company": company, "designation": title},
                                  {"company": "unrelated"}],
             "profile_url_linkedin": link, "current-city": city, "current-state": "CA",
             "current-country": "US"}
            for company, title, city, link in (
                ("Z", "Senior", "Oakland", ""),
                ("A", "Editor", "Oakland", "https://example.org/in/unsafe"),
                ("A", "Advisor", "Oakland", "https://uk.linkedin.com/in/B/?trk=example"),
                ("A", "Advisor", "Oakland", "linkedin.com/in/a#tracking"),
                ("A", "Advisor", "Fremont", "https://linkedin.com/in/../company/other"),
                ("sam@example.org", "555-555-0123", "<unsafe>", "https://linkedin.com.evil/in/x"),
            )
        ]
        rows.extend([{"name": SAM["name"]}, {**SAM, "visible_to_members": False},
                     {**SAM, "visible_to_members": 1}, {**SAM, "visible_to_members": "yes"}])
        local = {**SAM_CARD, "organization": "A", "role": "Advisor", "location": "Oakland, CA, US"}
        expected = [
            {**local, "location": "Fremont, CA, US"},
            {**local, "linkedin": "https://www.linkedin.com/in/a"},
            {**local, "linkedin": "https://www.linkedin.com/in/b"},
            {**local, "role": "Editor"},
            {**local, "organization": "Z", "role": "Senior"},
            {**SAM_CARD, "location": "CA, US", "organization": "unrelated"},
        ]
        for order in (rows, rows[::-1]):
            with self.client(lambda: iter(order)) as client:
                self.assert_cards(self.call(client, {"name": SAM["name"]}), expected)

    def test_unsafe_names_and_invalid_links(self):
        with self.client(lambda: [{**SAM, "name": "private@example.org"},
                                  {**SAM, "profile_url_linkedin": "https://linkedin.com/in/%2e%2e"}]) as client:
            self.assert_cards(self.call(client, {"name": "private@example.org"}), [])
            self.assert_cards(self.call(client, {"name": SAM["name"]}), [SAM_CARD])

    def test_exact_name_pages_reauthorize_and_reject_invalid_page(self):
        reader = Mock(return_value=[{**SAM, "current-city": f"City {n:02d}"} for n in range(11)])
        with self.client(reader) as client:
            for page in (0, -1, 1.5, True, "1", None, 100001):
                self.assert_error(self.call(client, {"name": SAM["name"], "page": page}), "INVALID_ARGUMENTS")
            reader.assert_not_called()
            args = {"name": SAM["name"], "page": 2}
            result = self.call(client, args)
            self.assert_cards(result, [{**SAM_CARD, "location":"City 10"}], total=11, page=2)
            self.assertEqual(self.call(client, {"name":"Sam Example [page 2]"}), result)
            self.assertIn("original name", self.call(client, {"name":"Sam Example"})["structuredContent"]["pagination"])
            reader.reset_mock()
            self.roster.clear()
            self.assert_error(self.call(client, args), "ACCESS_DENIED")
            reader.assert_not_called()

    def test_denials_do_not_disclose_names_or_query_directory(self):
        reader = Mock(return_value=[SAM])
        for options in ({"kind": "partner"}, {"active": False}):
            with self.client(reader, **options) as client:
                self.assertNotIn(LOOKUP, self.names(client))
                for name in (SAM["name"], "Missing"):
                    self.assert_error(self.call(client, {"name": name}), "ACCESS_DENIED")
        reader.assert_not_called()
        with self.client(None) as client:
            self.assertNotIn(LOOKUP, self.names(client))
            self.assert_error(self.call(client, {"name": SAM["name"]}), "ACCESS_DENIED")
            self.assertIs(self.call(client, {}, "gmg_member_fixture")["isError"], False)
        with self.client(reader) as client:
            self.assert_cards(self.call(client, {"name": SAM["name"]}), [SAM_CARD])
            self.roster.pop(SUBJECT)
            self.assertNotIn(LOOKUP, self.names(client))
            self.assert_error(self.call(client, {"name": SAM["name"]}), "ACCESS_DENIED")
        reader.assert_called_once_with()

    def test_directory_failure_is_private(self):
        with self.client(Mock(side_effect=RuntimeError("sensitive@example.org"))) as client:
            self.assert_error(self.call(client, {"name": SAM["name"]}), "DIRECTORY_UNAVAILABLE")

    def test_partner_lookup_denial_preserves_quota(self):
        reader = Mock(return_value=[SAM])
        audit = []
        usage = PartnerUsage({SUBJECT: "example"}, enabled=True, audit_sink=audit,
                             clock=lambda: datetime(2030, 1, 1, tzinfo=timezone.utc))
        with self.client(reader, kind="partner", usage=usage) as client:
            self.assertIn("gmg_partner_fixture", self.names(client))
            self.assertNotIn(LOOKUP, self.names(client))
            self.assert_error(self.call(client, {"name": SAM["name"]}), "ACCESS_DENIED")
            self.assertEqual(audit, [])
            reader.assert_not_called()
            for _ in range(2):
                self.assertIs(self.call(client, {}, "gmg_partner_fixture")["isError"], False)
            self.assert_error(self.call(client, {}, "gmg_partner_fixture"), "QUOTA_EXCEEDED")
