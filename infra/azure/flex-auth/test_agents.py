"""Desk browser consent uses only authorized identity and explicit, bound decisions."""

import json
import os
import re
from time import time
from unittest import TestCase
from unittest.mock import patch
from urllib.parse import urlsplit

from test_desk import ORIGIN, KEY, flex
from agent_grants import digest

MCP = "https://mcp-test.azurewebsites.net"
TICKET = "t" * 43
URL = "/api/desk/agents"
PATH = URL + "?ticket=" + TICKET


class ConsentRecords:
    def __init__(self):
        self.rows = {"requests/" + digest(TICKET): ({"expires": int(time()) + 10, "aud": MCP + "/mcp",
                     "name": "<test>", "return": "https://client.example.org/cb"}, 1)}

    def get(self, key):
        row, etag = self.rows.get(key, (None, None))
        return (dict(row) if row else None, etag)

    def put(self, key, data, version=None):
        if version != self.get(key)[1]:
            return False
        self.rows[key] = data, (version or 0) + 1
        return True


class TestConsent(TestCase):
    def setUp(self):
        self.store = ConsentRecords()
        self.enterContext(patch.dict(os.environ, {"GMG_MCP_STORAGE": "https://fixture.blob.core.windows.net",
                                                  "GMG_MCP_ORIGIN": MCP}))
        self.enterContext(patch.object(flex.agent_grants, "records", return_value=self.store))
        self.lookup = self.enterContext(patch.object(flex, "lookup_member_key", return_value="member"))
        self.client = flex.web.test_client()

    def get(self, path):
        return self.client.get(path, base_url=ORIGIN)

    def post(self, proof, choice, origin=ORIGIN):
        return self.client.post(URL, base_url=ORIGIN, headers={"Origin": origin},
                                data={"proof":proof, "choice":choice})

    def session(self):
        token = flex.cipher.encrypt(json.dumps({"sub":"member", "rosterKey":KEY}).encode()).decode().rstrip("=")
        self.client.set_cookie(flex.DESK_COOKIE, token, domain=urlsplit(ORIGIN).hostname, secure=True)

    def proof(self, path):
        response = self.get(path)
        self.assertEqual(response.status_code,200)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertEqual(response.headers["Referrer-Policy"], "origin")
        if path == PATH:
            self.assertIn(b"&lt;test&gt;",response.data)
            self.assertIn(b"client.example.org",response.data)
        return re.search(rb'name="proof" value="([^"]+)"',response.data)[1].decode()

    def test_start_and_return(self):
        self.assertEqual(self.get(PATH).location, "/api/start?desk=flex&agent="+TICKET)
        with flex.web.test_request_context(base_url=ORIGIN):
            self.assertIn(PATH.encode(), flex.desk_session_delivery({"sub":"member"},agent=TICKET).data)
        self.assertEqual(self.get(URL+"?ticket=bad").status_code,400)
        with patch.dict(os.environ,{"GMG_MCP_ORIGIN":""}):
            self.assertEqual(self.get(URL).status_code,404)

    def test_allow_replay_revoke(self):
        self.session()
        proof = self.proof(PATH)
        self.assertEqual(self.post(proof,"allow",MCP).status_code,403)
        self.assertEqual(self.post(proof,"allow","null").status_code,403)
        self.assertEqual(self.post("invalid","allow").status_code,403)
        r = self.post(proof,"allow")
        self.assertIn((MCP+"/finish?ticket="+TICKET).encode(),r.data)
        self.assertEqual(self.post(proof,"allow").status_code,410)
        row = self.store.get("requests/"+digest(TICKET))[0]
        self.assertEqual(row["key"],KEY)
        self.assertEqual(self.post(self.proof(URL),"revoke").status_code,303)
        self.assertNotEqual(row["generation"],self.store.get("members/"+digest("member"))[0]["generation"])

    def test_session_substitution_and_denial(self):
        self.session()
        proof = self.proof(PATH)
        self.session()
        self.assertEqual(self.post(proof,"allow").status_code,403)
        self.lookup.return_value=None
        self.assertEqual(self.get(PATH).status_code,403)
        self.lookup.return_value="member"
        self.assertEqual(self.post(self.proof(PATH),"deny").status_code,200)
        row = self.store.get("requests/"+digest(TICKET))[0]
        self.assertEqual(row["decision"],"deny")
        self.assertNotIn("key",row)
