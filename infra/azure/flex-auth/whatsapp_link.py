"""One-time pairing of an enrolled WhatsApp sender with a verified roster key."""

import re
from hmac import compare_digest, digest
from secrets import randbelow, token_urlsafe
from time import time

from azure.core import MatchConditions
from azure.core.exceptions import HttpResponseError, ResourceNotFoundError
from azure.data.tables import UpdateMode

PARTITION = "gmg-whatsapp-link"
TICKET = re.compile(r"([a-f0-9]{64})\.([A-Za-z0-9_-]{43})")
KEY = re.compile(r"[a-f0-9]{64}")
CODE = re.compile(r"[0-9]{8}")
CHALLENGE_AGE = 600
LINK_AGE = 30 * 86400
MAX_TRIES = 5


class LinkStore:
    def __init__(self, table, secret: str):
        if len(secret.encode()) < 32:
            raise ValueError("Configure a distinct WhatsApp link secret.")
        self.table = table
        self.secret = secret.encode()

    def _hash(self, *parts: str) -> str:
        return digest(self.secret, ":".join(parts).encode(), "sha256").hex()

    def _sender(self, sender: str) -> str:
        return self._hash("sender", sender)

    def _read(self, tag: str):
        try:
            return self.table.get_entity(PARTITION, tag)
        except ResourceNotFoundError:
            return None

    def _replace(self, tag, old, **fields):
        entity = {"PartitionKey": PARTITION, "RowKey": tag, **fields}
        if old is None:
            self.table.create_entity(entity)
        else:
            self.table.update_entity(entity, mode=UpdateMode.REPLACE, etag=old.metadata["etag"],
                                     match_condition=MatchConditions.IfNotModified)

    @staticmethod
    def _current(row, stage: str) -> bool:
        return row is not None and row.get("Stage") == stage and row.get("Until", 0) > int(time())

    def issue(self, sender: str) -> str:
        tag = self._sender(sender)
        for _ in range(3):
            row = self._read(tag)
            if row and row.get("Stage") in ("ticket", "confirm", "linked") and row.get("Until", 0) > int(time()):
                return ""
            nonce = token_urlsafe(32)
            try:
                self._replace(tag, row, Stage="ticket", Until=int(time()) + CHALLENGE_AGE,
                              Challenge=self._hash("ticket", tag, nonce))
                return f"{tag}.{nonce}"
            except HttpResponseError as exc:
                if exc.status_code not in (409, 412, 404):
                    raise
        raise ValueError("WhatsApp linking is busy.")

    def _ticket(self, token: str):
        if not (match := TICKET.fullmatch(token)):
            return None, None
        tag, nonce = match.groups()
        row = self._read(tag)
        if not self._current(row, "ticket") or not compare_digest(
            row.get("Challenge", ""), self._hash("ticket", tag, nonce)
        ):
            return None, None
        return tag, row

    def valid_ticket(self, token: str) -> bool:
        return self._ticket(token)[0] is not None

    def authorize(self, token: str, roster_key: str) -> str | None:
        if not KEY.fullmatch(roster_key):
            return None
        tag, row = self._ticket(token)
        if tag is None:
            return None
        code = f"{randbelow(100_000_000):08d}"
        try:
            self._replace(tag, row, Stage="confirm", Until=int(time()) + CHALLENGE_AGE,
                          Challenge=self._hash("code", tag, code), RosterKey=roster_key, Tries=0)
        except HttpResponseError as exc:
            if exc.status_code in (404, 412):
                return None
            raise
        return code

    def confirm(self, sender: str, code: str, is_member) -> bool:
        tag = self._sender(sender)
        if not CODE.fullmatch(code):
            return False
        for _ in range(3):
            row = self._read(tag)
            if not self._current(row, "confirm") or row["Tries"] >= MAX_TRIES:
                return False
            key = row["RosterKey"]
            matches = compare_digest(row["Challenge"], self._hash("code", tag, code))
            active = matches and bool(KEY.fullmatch(key) and is_member(key))
            try:
                if active:
                    self._replace(tag, row, Stage="linked", Until=int(time()) + LINK_AGE, RosterKey=key)
                elif matches or row["Tries"] + 1 >= MAX_TRIES:
                    self._replace(tag, row, Stage="closed")
                else:
                    self._replace(tag, row, Stage="confirm", Until=row["Until"], Challenge=row["Challenge"],
                                  RosterKey=key, Tries=row["Tries"] + 1)
                return active
            except HttpResponseError as exc:
                if exc.status_code not in (404, 412):
                    raise
        return False

    def linked_key(self, sender: str) -> str | None:
        row = self._read(self._sender(sender))
        if self._current(row, "linked") and KEY.fullmatch(row.get("RosterKey", "")):
            return row["RosterKey"]
        return None

    def unlink(self, sender: str) -> None:
        tag = self._sender(sender)
        for _ in range(3):
            row = self._read(tag)
            if row is None:
                return
            try:
                self.table.delete_entity(PARTITION, tag, etag=row.metadata["etag"],
                                         match_condition=MatchConditions.IfNotModified)
                return
            except ResourceNotFoundError:
                return
            except HttpResponseError as exc:
                if exc.status_code != 412:
                    raise
        raise ValueError("WhatsApp unlinking is busy.")
