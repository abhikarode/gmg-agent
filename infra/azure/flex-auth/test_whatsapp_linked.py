import json
import os
import re
import unittest
from concurrent.futures import ThreadPoolExecutor
from time import time
from unittest.mock import call, patch
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from azure.data.tables import TableServiceClient

from test_desk import EMAIL, KEY, ORIGIN, flex
from test_whatsapp import DESK, SENDER, SETTINGS, event
import whatsapp_desk as desk
import whatsapp_pilot
from people_match import MatchResponse, MemberMatch
from whatsapp_link import CHALLENGE_AGE, PARTITION, LinkStore

OTHER = "16505550101"
OPTIONS = {**SETTINGS, "GMG_WHATSAPP_LINKED_ANSWERS_ENABLED": "1",
           "GMG_WHATSAPP_TESTERS": SENDER + "," + OTHER, "GMG_WHATSAPP_MONTHLY_LIMIT": "25"}
SYNTHETIC_SECRET = "fixture-secret-" + "x" * 32
PUBLIC = {"kind": "public", "source": "women", "answer": "Each Woman Champion supports women entrepreneurs."}
MEMBER = {"kind": "member", "name": "Nisha Pilot"}


def question(values):
    return desk.Question.model_validate({
        "kind": "unknown", "source": "about", "answer": "", "name": "", "need": "", "location": "", **values,
    })


class WhatsAppAnswerTest(unittest.TestCase):
    def test_schema_and_public_answer_use_no_directory(self):
        with patch.object(desk, "hosted_inference") as model, patch.object(desk, "link_store") as store, \
                patch.object(desk, "find_people") as directory, patch.object(desk, "exact_members") as exact:
            model.return_value.complete.return_value = question(PUBLIC).model_dump_json()
            text = desk.reply(SENDER, "How does GMG support women entrepreneurs?", DESK, ORIGIN, None)
            self.assertIn("Each Woman Champion", text)
            self.assertIn(desk.WOMEN_ENTREPRENEURS, text)
            self.assertNotIn(SENDER, model.return_value.complete.call_args.args[1])
            self.assertEqual(store.return_value.mock_calls, [])
            directory.assert_not_called()
            exact.assert_not_called()

    def test_only_desk_safe_profile_fields_and_links(self):
        self.assertEqual(desk.profile_text(
            "Nisha Pilot", "sensitive@example.test", "https://example.test/link",
            ["Cloud architecture", "+1 650 555 0100"],
        ), "Nisha Pilot\nExpertise: Cloud architecture")
        self.assertIn("https://www.linkedin.com/in/nishapilot/", desk.profile_text(
            "Nisha Pilot", "Engineer", "https://www.linkedin.com/in/NishaPilot?test=private",
        ))

    def test_exact_name_does_not_substitute_other_people(self):
        with patch.object(desk, "exact_members", return_value=[]), patch.object(desk, "find_people") as semantic:
            self.assertIn("couldn’t find", desk.member_answer(question(MEMBER)))
            semantic.assert_not_called()

    def test_greeting_and_accented_name_use_the_linked_directory_without_ai(self):
        body = "Hey who is Nisha Pilót"
        card = {"name": "Nisha Pilot", "role": "Fixture engineer", "linkedin": "https://linkedin.com/in/nishapilot"}
        with patch.object(desk, "hosted_inference", side_effect=desk.HostedModelUnavailable) as model, \
                patch.object(desk, "link_store") as link_store, \
                patch.object(desk, "exact_members", side_effect=[[], [card]]) as exact:
            store = link_store.return_value
            store.linked_key.return_value = None
            store.issue.return_value = "fixture-ticket"
            self.assertIn("link your verified LinkedIn account", desk.reply(SENDER, body, DESK, ORIGIN, None))
            exact.assert_not_called()

            store.linked_key.return_value = KEY
            self.assertIn("doesn’t have active GMG membership",
                          desk.reply(SENDER, body, DESK, ORIGIN, lambda key: False))
            exact.assert_not_called()

            answer = desk.reply(SENDER, body, DESK, ORIGIN, lambda key: key == KEY)
            self.assertIn("Nisha Pilot", answer)
            self.assertIn("https://www.linkedin.com/in/nishapilot/", answer)
            self.assertEqual(exact.call_args_list, [call("Nisha Pilót"), call("Nisha Pilot")])
            model.assert_not_called()

    def test_organization_and_leadership_questions_still_use_the_classifier(self):
        with patch.object(desk, "hosted_inference") as model:
            model.return_value.complete.return_value = question(PUBLIC).model_dump_json()
            for text in ("Who is Garje Marathi Global?", "Who is The Founder?"):
                with self.subTest(text=text):
                    self.assertEqual(desk.classify(text).kind, "public")
            self.assertEqual(model.return_value.complete.call_count, 2)

    def test_bay_area_ai_question_requires_linked_membership_before_search(self):
        body = "Who in GMG can help with artificial intelligence in the Bay Area?"
        card = MemberMatch(name="Nisha Pilot", summary="AI researcher", expertise=["Artificial intelligence"],
                           linkedin="https://www.linkedin.com/in/nishapilot", evidence="fixture", source="fixture")
        result = MatchResponse(members=[card], place="Bay Area", ranking="directory", model="fixture")
        with patch.object(desk, "hosted_inference", side_effect=desk.HostedModelUnavailable), \
                patch.object(desk, "link_store") as link_store, \
                patch.object(desk, "find_people", return_value=(result, "pilot allowance reached")) as search:
            store = link_store.return_value
            store.linked_key.return_value = None
            store.issue.return_value = "fixture-ticket"
            self.assertIn("link your verified LinkedIn account",
                          desk.reply(SENDER, body, DESK, ORIGIN, lambda key: True))
            search.assert_not_called()

            store.linked_key.return_value = KEY
            self.assertIn("doesn’t have active GMG membership",
                          desk.reply(SENDER, body, DESK, ORIGIN, lambda key: False))
            search.assert_not_called()

            reply = desk.reply(SENDER, body, DESK, ORIGIN, lambda key: key == KEY)
            self.assertIn("AI allowance reached. Directory results:", reply)
            self.assertIn("Nisha Pilot", reply)
            self.assertIn("https://www.linkedin.com/in/nishapilot/", reply)
            search.assert_called_once_with("artificial intelligence", "Bay Area")


@unittest.skipUnless(os.getenv("GMG_TEST_TABLE_CONNECTION_STRING"), "Azurite Table endpoint not configured")
class WhatsAppLinkIntegrationTest(unittest.TestCase):
    def setUp(self):
        store = TableServiceClient.from_connection_string(os.environ["GMG_TEST_TABLE_CONNECTION_STRING"])
        name = "whatsapplink" + uuid4().hex
        table = store.create_table(name)
        self.addCleanup(store.delete_table, name)
        self.link = LinkStore(table, SYNTHETIC_SECRET)
        self.table = table
        env = patch.dict(os.environ, OPTIONS)
        env.start()
        self.addCleanup(env.stop)
        self.client = flex.web.test_client()

    def post(self, name, text, sender=SENDER):
        from test_whatsapp import sign

        body = json.dumps(event(name, text, sender=sender)).encode()
        return self.client.post("/api/whatsapp", base_url=ORIGIN, data=body,
                                headers={"X-Hub-Signature-256": sign(body)})

    def callback(self, ticket, verified=True):
        with self.client.session_transaction(base_url=ORIGIN) as session:
            session.update(starting=True, desk=True, whatsapp=ticket)
        claims = {"sub": "fixture-sub", "name": "Fixture Name", "email": EMAIL, "email_verified": verified}
        with patch.object(flex.oauth.linkedin, "authorize_access_token", return_value={}), \
                patch.object(flex.oauth.linkedin, "parse_id_token", return_value=claims):
            return self.client.get("/api/callback/linkedin", base_url=ORIGIN)

    def test_signed_chat_links_via_active_linkedin_and_revocation_fails_closed(self):
        card = {"name": "Nisha Pilot", "role": "Engineer", "company": "Synthetic",
                "linkedin": "https://linkedin.com/in/nishapilot", "email": "private@example.test"}
        with patch.object(desk, "link_store", return_value=self.link), \
                patch.object(whatsapp_pilot, "reply_table", return_value=self.table), \
                patch.object(whatsapp_pilot.requests, "post") as meta, \
                patch.object(desk, "classify", return_value=question(MEMBER)), \
                patch.object(flex, "lookup_member_key", return_value="fixture-member") as roster, \
                patch.object(desk, "exact_members", return_value=[card]) as directory:
            meta.return_value.status_code = 200

            def answer():
                return meta.call_args.kwargs["json"]["text"]["body"]

            self.assertEqual(self.post("before", "Who is Nisha Pilot?").status_code, 200)
            directory.assert_not_called()
            link = answer().splitlines()[-1]
            ticket = parse_qs(urlsplit(link).query)["whatsapp"][0]
            self.assertNotIn(SENDER, link)
            self.assertEqual(self.callback(ticket, verified=False).status_code, 403)
            html = self.callback(ticket)
            self.assertEqual(html.status_code, 200)
            self.assertEqual(html.headers["Cache-Control"], "no-store")
            code = re.search(rb"link [0-9]{8}", html.data)[0].decode()
            self.assertEqual(self.callback(ticket).status_code, 410)
            self.assertEqual(self.post("wrong-sender", code, OTHER).status_code, 200)
            self.assertIn("didn’t link", answer())
            directory.assert_not_called()
            self.assertEqual(self.post("confirm", code).status_code, 200)
            self.assertIn("LinkedIn is verified", answer())
            self.assertEqual(self.post("replay-code", code).status_code, 200)
            self.assertIn("didn’t link", answer())
            self.assertEqual(self.post("member", "Who is Nisha Pilot?").status_code, 200)
            self.assertIn("Nisha Pilot", answer())
            self.assertIn("Engineer at Synthetic", answer())
            self.assertIn("https://www.linkedin.com/in/nishapilot/", answer())
            self.assertNotIn("private@example.test", answer())
            directory.assert_called_once_with("Nisha Pilot")
            count = meta.call_count
            self.assertEqual(self.post("member", "Who is Nisha Pilot?").status_code, 200)
            self.assertEqual(meta.call_count, count)
            roster.return_value = None
            self.assertEqual(self.post("revoked", "Who is Nisha Pilot?").status_code, 200)
            self.assertIn("doesn’t have active GMG membership", answer())
            directory.assert_called_once()
            self.assertIsNone(self.link.linked_key(SENDER))

    def test_conditional_issuance_expiry_attempts_and_unlink(self):
        ticket = self.link.issue(SENDER)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: self.link.authorize(ticket, KEY), range(2)))
        code, = filter(None, results)
        self.assertFalse(self.link.confirm(OTHER, code, lambda _: True))
        self.assertTrue(self.link.confirm(SENDER, code, lambda _: True))
        self.assertEqual(self.link.linked_key(SENDER), KEY)
        stored = json.dumps(list(self.table.query_entities(f"PartitionKey eq '{PARTITION}'")))
        self.assertNotIn(SENDER, stored)
        self.assertNotIn(ticket, stored)
        self.link.unlink(SENDER)
        self.assertIsNone(self.link.linked_key(SENDER))
        ticket = self.link.issue(SENDER)
        code = self.link.authorize(ticket, KEY)
        with patch("whatsapp_link.time", return_value=time() + CHALLENGE_AGE + 1):
            self.assertFalse(self.link.confirm(SENDER, code, lambda _: True))
            self.assertFalse(self.link.valid_ticket(ticket))
        self.link.unlink(SENDER)
        code = self.link.authorize(self.link.issue(SENDER), KEY)
        bad = "00000000" if code != "00000000" else "11111111"
        for _ in range(5):
            self.assertFalse(self.link.confirm(SENDER, bad, lambda _: True))
        self.assertFalse(self.link.confirm(SENDER, code, lambda _: True))

    def test_semantic_match_keeps_location_and_directory_fallback_label(self):
        ticket = self.link.issue(SENDER)
        code = self.link.authorize(ticket, KEY)
        self.assertTrue(self.link.confirm(SENDER, code, lambda _: True))
        match = MemberMatch(name="Nisha Pilot", summary="Cloud engineer", expertise=["Cloud architecture"],
                            linkedin="https://www.linkedin.com/in/nishapilot", evidence="fixture", source="fixture")
        result = MatchResponse(members=[match], place="Bay Area", ranking="directory", model="fixture")
        need = "Someone who can design a cloud migration"
        with patch.object(desk, "link_store", return_value=self.link), \
                patch.object(whatsapp_pilot, "reply_table", return_value=self.table), \
                patch.object(whatsapp_pilot.requests, "post") as meta, \
                patch.object(desk, "classify", return_value=question({
                    "kind": "member", "need": need, "location": "Bay Area",
                })), patch.object(flex, "lookup_member_key", return_value="fixture-member"), \
                patch.object(desk, "find_people", return_value=(result, "pilot allowance reached")) as search:
            meta.return_value.status_code = 200
            self.assertEqual(self.post("need", "Who can help me move an app to the cloud near SF?").status_code, 200)
            body = meta.call_args.kwargs["json"]["text"]["body"]
            self.assertIn("AI allowance reached. Directory results:", body)
            self.assertIn("Cloud architecture", body)
            self.assertIn("https://www.linkedin.com/in/nishapilot/", body)
            search.assert_called_once_with(need, "Bay Area")
