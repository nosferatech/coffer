"""Minting, listing and revoking tokens over the API (design.md §3, §5, step 3 of §12), on both kinds of instance.

Each test runs the real service against its own database, as the service's login, which holds exactly the grants of
db/grants.sql: so every call here also shows that minting and revoking need no more than SELECT and INSERT on
`tokens` and UPDATE of `revoked_at`.
"""
import hashlib
import json
import socket
import unittest
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional
from unittest import mock

from harness import DAY, DocsTestCase

from coffer_service import settings as settings_module, tokens  # noqa: E402

UNSET = object()
ENTRY_KEYS = {"id", "label", "scopes", "minted_by", "created_at", "expires", "revoked_at", "active"}


def iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def parse_iso(text: str) -> datetime:
    return datetime.fromisoformat(text[:-1] + "+00:00")


def raw_answer(port: int, data: bytes) -> bytes:
    """The whole answer to `data`, without its Date header (the one part two identical answers may differ in)."""
    with socket.create_connection(("127.0.0.1", port), timeout=30) as s:
        s.sendall(data)
        chunks = []
        while True:
            chunk = s.recv(65536)
            if not chunk:
                break
            chunks.append(chunk)
    head, sep, body = b"".join(chunks).partition(b"\r\n\r\n")
    lines = [line for line in head.split(b"\r\n") if not line.lower().startswith(b"date:")]
    return b"\r\n".join(lines) + sep + body


class TokenCallsTestCase(DocsTestCase):
    """A service with an admin token, and helpers for the three token calls."""

    def mint(self, by: str, scopes: Any, label: str = "Minted", expires: Any = UNSET,
             extra: Optional[Dict[str, Any]] = None, port: Optional[int] = None):
        body: Dict[str, Any] = {"label": label, "scopes": scopes}
        if expires is not UNSET:
            body["expires"] = expires
        body.update(extra or {})
        return self.call("POST", "/v1/tokens", token=by, body=body, port=port)

    def minted(self, by: str, scopes: List[str], **kw) -> Dict[str, Any]:
        status, _, body = self.mint(by, scopes, **kw)
        assert status == 201, (status, body)
        return body

    def listing(self, by: str, query: str = "", port: Optional[int] = None):
        return self.call("GET", "/v1/tokens" + query, token=by, port=port)

    def revoke_call(self, by: str, token_id: str, port: Optional[int] = None):
        return self.call("DELETE", "/v1/tokens/" + token_id, token=by, port=port)

    def whoami(self, secret: str, port: Optional[int] = None):
        return self.call("GET", "/v1/whoami", token=secret, port=port)

    def organiser(self, scopes=("write:games/sheets", "mint:games/sheets"), **kw) -> Dict[str, Any]:
        """A mint token, minted by the admin over the API as §3's example organiser's page."""
        return self.minted(self.admin, list(scopes), label="Organiser", **kw)

    def count_tokens(self) -> int:
        return self.as_owner("select count(*) from tokens")[0][0]


class MintScopeTest(TokenCallsTestCase):
    """§3: "mint:<path> lets a token make other tokens, but never stronger than itself." """

    def test_an_admin_mints_any_scope_admin_and_mint_included(self):
        # "Only an admin mints those."
        for scopes in (["admin"], ["write:games", "mint:games"], ["read:anything/at/all"]):
            with self.subTest(scopes=scopes):
                body = self.minted(self.admin, scopes)
                self.assertEqual((body["scopes"], body["minted_by"]), (scopes, self.admin_id))
                self.assertEqual(self.whoami(body["token"])[2]["scopes"], scopes)

    def test_a_mint_token_mints_read_and_write_at_or_below_its_path(self):
        # "a token with write:games/sheets and mint:games/sheets can mint read or write at any path under
        # games/sheets"
        org = self.organiser()
        for scopes in (["read:games/sheets/alice"], ["write:games/sheets/alice"], ["write:games/sheets"],
                       ["read:games/sheets", "write:games/sheets/bob"]):
            with self.subTest(scopes=scopes):
                body = self.minted(org["token"], scopes)
                self.assertEqual((body["scopes"], body["minted_by"]), (scopes, org["id"]))
                self.assertEqual(self.whoami(body["token"])[2]["scopes"], scopes)

    def test_a_mint_token_never_mints_stronger_than_itself_and_stores_nothing(self):
        # "and nothing wider"; "It can never mint admin or mint". Every way round, one request at a time, and mixed
        # with a good scope in one request (all or nothing).
        org = self.organiser()
        before = self.count_tokens()
        bad = [["admin"], ["mint:games/sheets"], ["mint:games/sheets/alice"], ["read:games"], ["write:games"],
               ["read:games/sheets-old"], ["read:games/sheet"], ["write:games/sheetsx/alice"], ["read:games/notes"],
               ["read:other"], ["read:games/sheets/alice", "read:games"],
               ["write:games/sheets/alice", "mint:games/sheets/alice"], ["read:games/sheets", "admin"]]
        answers = set()
        for scopes in bad:
            with self.subTest(scopes=scopes):
                status, headers, body = self.mint(org["token"], scopes)
                self.assertEqual((status, body["error"]), (403, "forbidden"))
                answers.add(json.dumps(body))
        self.assertEqual(len(answers), 1)                    # one answer, whatever was asked
        self.assertEqual(self.count_tokens(), before)
        self.assertEqual(self.mint(org["token"], ["read:games/sheets/alice", "read:games/sheets"])[0], 201)

    def test_a_minter_whose_own_scopes_are_narrower_than_its_mint_path(self):
        # "and the minting token itself holds that scope (its own write covers read)"
        org = self.organiser(["mint:games", "write:games/sheets", "read:games/notes"])
        self.assertEqual(self.mint(org["token"], ["write:games/sheets/a"])[0], 201)
        self.assertEqual(self.mint(org["token"], ["read:games/sheets/a"])[0], 201)   # write covers read
        self.assertEqual(self.mint(org["token"], ["read:games/notes/x"])[0], 201)
        self.assertEqual(self.mint(org["token"], ["write:games/notes/x"])[0], 403)   # it may only read there
        self.assertEqual(self.mint(org["token"], ["read:games/other"])[0], 403)
        self.assertEqual(self.mint(org["token"], ["read:games"])[0], 403)

    def test_a_token_minted_by_a_mint_token_cannot_mint(self):
        # "delegation stops after one step": what a mint token mints holds no mint scope, so it cannot mint.
        org = self.organiser()
        member = self.minted(org["token"], ["write:games/sheets/alice"])
        status, _, body = self.mint(member["token"], ["read:games/sheets/alice"])
        self.assertEqual((status, body["error"]), (403, "forbidden"))

    def test_scopes_on_a_dropped_or_never_created_collection_can_be_minted(self):
        # Ruling (design.md §3): minting looks at no collection; a scope is about a path.
        self.create("games/sheets")
        self.create("games/gone")
        self.drop("games/gone")
        org = self.organiser(["write:games", "mint:games"])
        for scopes in (["write:games/sheets/alice"], ["read:games/gone"], ["read:games/never/created"]):
            with self.subTest(scopes=scopes):
                self.assertEqual(self.mint(org["token"], scopes)[0], 201)

    def test_a_minted_token_works_within_its_scopes_and_no_further(self):
        self.create("games/sheets")
        org = self.organiser()
        alice = self.minted(org["token"], ["write:games/sheets/alice"], label="Alice's sheet")["token"]
        status, _, body = self.put("games/sheets/alice", {"hp": 7}, token=alice, create=True)
        self.assertEqual((status, body["writer"]), (201, "Alice's sheet"))
        self.assertEqual(self.put("games/sheets/bob", {}, token=alice, create=True)[0], 403)

    def test_a_token_that_could_never_be_accepted_is_not_minted(self):
        # Ruling: the mint answer's "active" comes from tokens.judge, on the chain the token check will read; a mint
        # whose token that check would refuse is refused (403), not stored. Only rows the API never writes reach
        # it: here a chain of mint tokens, each made by the one before, from one made on the server.
        prev, chain = None, []
        for i in range(tokens.MAX_CHAIN + 1):
            prev, secret = self.make_token(["write:games", "mint:games"], f"link {i}", minted_by=prev)
            chain.append(secret)
        self.assertEqual(self.whoami(chain[-1])[0], 200)                   # the deepest link is still accepted
        before = self.count_tokens()
        status, _, body = self.mint(chain[-1], ["read:games/a"])
        self.assertEqual((status, body["error"]), (403, "forbidden"))
        self.assertEqual(self.count_tokens(), before)
        body = self.minted(chain[-2], ["read:games/a"])                    # one link less deep: accepted
        self.assertTrue(body["active"])
        self.assertEqual(self.whoami(body["token"])[0], 200)

    def test_the_depth_rule_comes_before_the_expiry_check(self):
        # A minter whose tokens could never be accepted gets that answer (403), not a 400 about the expiry it asked.
        prev, chain = None, []
        for i in range(tokens.MAX_CHAIN + 1):
            prev, secret = self.make_token(["write:games", "mint:games"], f"link {i}", minted_by=prev)
            chain.append(secret)
        status, _, body = self.mint(chain[-1], ["read:games/a"], expires="2000-01-01T00:00:00Z")
        self.assertEqual((status, body["error"]), (403, "forbidden"))
        status, _, body = self.mint(chain[-2], ["read:games/a"], expires="2000-01-01T00:00:00Z")
        self.assertEqual((status, body["error"]), (400, "bad_request"))

    def test_tokens_without_admin_or_mint_cannot_use_the_token_calls(self):
        # §5: the three calls need "admin, or mint".
        _, reader = self.make_token(["read:games"])
        _, writer = self.make_token(["write:games"])
        some_id = self.organiser()["id"]
        for secret in (reader, writer):
            for status_body in (self.mint(secret, ["read:games/x"]), self.listing(secret),
                                self.revoke_call(secret, some_id)):
                status, _, body = status_body
                self.assertEqual((status, body["error"]), (403, "forbidden"))
        self.assertIsNone(self.as_owner("select revoked_at from tokens where id = %s", (some_id,))[0][0])


class MintBodyTest(TokenCallsTestCase):
    """The mint body (§5): {"label", "scopes", "expires"}, and nothing else (ruling in design.md §3)."""

    def test_malformed_bodies_are_400_and_store_nothing(self):
        org = self.organiser()
        before = self.count_tokens()
        cases = [
            ({"scopes": ["read:games/sheets/a"]}, "no label"),
            ({"label": "x"}, "no scopes"),
            ({"label": "x", "scopes": ["read:games/sheets/a"], "minted_by": "0000000000000000"}, "an unknown key"),
            ({"label": "x", "scopes": []}, "an empty list"),
            ({"label": "x", "scopes": "read:games/sheets/a"}, "a string, not a list"),
            ({"label": "x", "scopes": [""]}, "an empty scope"),
            ({"label": "x", "scopes": ["read:Games/sheets"]}, "a malformed scope"),
            ({"label": "x", "scopes": ["read:games/sheets/"]}, "a malformed scope"),
            ({"label": "x", "scopes": ["delete:games/sheets"]}, "an unknown action"),
            ({"label": "x", "scopes": [1]}, "a number"),
            ({"label": "x", "scopes": [None]}, "null"),
            ({"label": "x", "scopes": ["read:games/sheets/a", "read:games/sheets/a"]}, "a scope twice"),
            ({"label": "x", "scopes": [f"read:games/sheets/a{i}" for i in range(33)]}, "33 scopes"),
            ({"label": "", "scopes": ["read:games/sheets/a"]}, "an empty label"),
            ({"label": " padded", "scopes": ["read:games/sheets/a"]}, "a padded label"),
            ({"label": "line\nbreak", "scopes": ["read:games/sheets/a"]}, "a control character"),
            ({"label": "line\u2028sep", "scopes": ["read:games/sheets/a"]}, "a line separator"),
            ({"label": "Operator\u202e", "scopes": ["read:games/sheets/a"]}, "a bidirectional override"),
            ({"label": "Oper\u200bator", "scopes": ["read:games/sheets/a"]}, "a zero-width space"),
            ({"label": "Oper\u00adator", "scopes": ["read:games/sheets/a"]}, "a soft hyphen"),
            ({"label": "x" * 201, "scopes": ["read:games/sheets/a"]}, "a label too long"),
            ({"label": 7, "scopes": ["read:games/sheets/a"]}, "a label that is not a string"),
        ]
        for body, why in cases:
            for secret in (org["token"], self.admin):
                with self.subTest(why=why, admin=secret == self.admin):
                    status, _, answer = self.call("POST", "/v1/tokens", token=secret, body=body)
                    self.assertEqual((status, answer["error"]), (400, "bad_request"))
        for raw in (b"[]", b"not json", b'{"label": "x", "label": "y", "scopes": ["read:games/sheets/a"]}'):
            with self.subTest(raw=raw):
                self.assertEqual(self.call("POST", "/v1/tokens", token=org["token"], body=raw)[0], 400)
        self.assertEqual(self.count_tokens(), before)

    def test_the_bounds_let_good_bodies_through(self):
        org = self.organiser()
        self.assertEqual(self.mint(self.admin, [f"read:games/a{i}" for i in range(32)])[0], 201)
        self.assertEqual(self.mint(org["token"], ["read:games/sheets/a"], label="x" * 200)[0], 201)
        self.assertEqual(self.mint(org["token"], ["read:games/sheets/a"], label="Zażółć")[0], 201)
        self.assertEqual(self.mint(org["token"], ["read:games/sheets/a"], label="Alice's sheet, page 2")[0], 201)
        self.assertEqual(self.mint(org["token"], ["read:games/sheets/a"], expires=None)[0], 201)


class ExpiryTest(TokenCallsTestCase):
    """§3: "A minted token's expiry cannot be later than its minter's: a later one asked for is shortened to the
    minter's, and the answer says the expiry it got." With the rulings of design.md §3 on no expiry asked, an admin
    minter, past expiries and the form of a time."""

    def setUp(self):
        super().setUp()
        self.org_expires = (datetime.now(timezone.utc) + 2 * DAY).replace(microsecond=0)
        self.org = self.organiser(expires=iso(self.org_expires))

    def stored(self, token_id: str) -> Optional[datetime]:
        return self.as_owner("select expires_at from tokens where id = %s", (token_id,))[0][0]

    def test_a_later_expiry_asked_is_shortened_to_the_minters(self):
        body = self.minted(self.org["token"], ["read:games/sheets/a"], expires=iso(self.org_expires + 3 * DAY))
        self.assertEqual(body["expires"], iso(self.org_expires))
        self.assertEqual(self.stored(body["id"]), self.org_expires)
        self.assertEqual(self.whoami(body["token"])[2]["expires"], iso(self.org_expires))

    def test_no_expiry_asked_gets_the_minters(self):
        for extra in ({}, {"expires": None}):
            with self.subTest(extra=extra):
                body = self.minted(self.org["token"], ["read:games/sheets/a"], extra=extra)
                self.assertEqual(body["expires"], iso(self.org_expires))
                self.assertEqual(self.stored(body["id"]), self.org_expires)

    def test_an_earlier_expiry_asked_is_kept(self):
        early = self.org_expires - DAY
        body = self.minted(self.org["token"], ["read:games/sheets/a"], expires=iso(early))
        self.assertEqual(body["expires"], iso(early))
        self.assertEqual(self.stored(body["id"]), early)
        self.assertEqual(self.whoami(body["token"])[2]["expires"], iso(early))

    def test_a_minter_without_expiry_gives_what_is_asked(self):
        org = self.organiser()
        later = (datetime.now(timezone.utc) + 30 * DAY).replace(microsecond=0)
        self.assertIsNone(self.minted(org["token"], ["read:games/sheets/a"])["expires"])
        self.assertEqual(self.minted(org["token"], ["read:games/sheets/a"], expires=iso(later))["expires"],
                         iso(later))

    def test_an_expiring_admin_caps_what_it_mints(self):
        # Ruling (design.md §3): every minter's effective expiry caps what it mints, an admin's included, so an
        # admin token that expires in a day cannot leave behind an admin token that never does.
        temp_id, temp = self.make_token(["admin"], "Temporary operator", expires_in=DAY)
        (temp_expires,) = self.as_owner("select expires_at from tokens where id = %s", (temp_id,))[0]
        for scopes in (["admin"], ["write:games", "mint:games"], ["read:games"]):
            with self.subTest(scopes=scopes, asked="later"):
                body = self.minted(temp, scopes, expires=iso(temp_expires + 10 * DAY))
                self.assertEqual((body["expires"], self.stored(body["id"])), (iso(temp_expires), temp_expires))
                self.assertEqual(self.whoami(body["token"])[2]["expires"], iso(temp_expires))
            with self.subTest(scopes=scopes, asked="none"):
                body = self.minted(temp, scopes)
                self.assertEqual((body["expires"], self.stored(body["id"])), (iso(temp_expires), temp_expires))
        early = (temp_expires - timedelta(hours=1)).replace(microsecond=0)
        body = self.minted(temp, ["admin"], expires=iso(early))
        self.assertEqual((body["expires"], self.stored(body["id"])), (iso(early), early))

    def test_the_admin_an_expiring_admin_mints_stops_no_later_than_its_minter(self):
        # The reviewer's case: the minter's day passes (its expiry moved into the past as the owner, standing in
        # for the clock, and the minted token's moved with it as its cap would have put it).
        temp_id, temp = self.make_token(["admin"], "Temporary operator", expires_in=DAY)
        made = self.minted(temp, ["admin"], label="Kept")
        self.assertEqual(self.stored(made["id"]), self.stored(temp_id))
        self.as_owner("update tokens set expires_at = now() - interval '1 second' where id in (%s, %s)",
                      (temp_id, made["id"]))
        self.assertEqual(self.whoami(temp)[0], 401)
        self.assertEqual(self.whoami(made["token"])[0], 401)

    def test_an_admin_without_expiry_mints_what_is_asked(self):
        # The first admin token has no expiry, and still mints tokens with none.
        later = (datetime.now(timezone.utc) + 10 * DAY).replace(microsecond=0)
        self.assertEqual(self.minted(self.admin, ["admin"], expires=iso(later))["expires"], iso(later))
        self.assertIsNone(self.minted(self.admin, ["admin"])["expires"])
        self.assertIsNone(self.minted(self.admin, ["read:games"], expires=None)["expires"])

    def test_a_token_an_admin_minted_does_not_depend_on_its_revocation(self):
        # What stays as designed: "A token minted by an admin does not depend on that admin token" (revocation).
        temp_id, temp = self.make_token(["admin"], "Temporary operator", expires_in=DAY)
        made = self.minted(temp, ["read:games"])
        self.revoke(temp_id)
        self.assertEqual(self.whoami(made["token"])[0], 200)

    def test_an_expiry_that_is_not_after_now_is_400(self):
        before = self.count_tokens()
        now = datetime.now(timezone.utc)
        for moment in (now - DAY, now - timedelta(seconds=1), datetime(1970, 1, 1, tzinfo=timezone.utc)):
            for secret in (self.admin, self.org["token"]):
                with self.subTest(moment=moment, admin=secret == self.admin):
                    status, _, body = self.mint(secret, ["read:games/sheets/a"], expires=iso(moment))
                    self.assertEqual((status, body["error"]), (400, "bad_request"))
        self.assertEqual(self.count_tokens(), before)

    def test_malformed_times_are_400(self):
        for value in ("2100-01-01", "2100-01-01T10:00:00", "2100-01-01 10:00:00Z", "2100-01-01t10:00:00z",
                      "tomorrow", "2100-13-01T00:00:00Z", "2100-02-30T00:00:00Z", "2100-01-01T24:00:00Z",
                      "2100-01-01T10:00:60Z", "2100-01-01T10:00:00.1234567Z", "2100-01-01T10:00:00+24:00",
                      "2100-01-01T10:00:00+05:60", "2100-01-01T10:00Z", "+2100-01-01T10:00:00Z",
                      "２１００-01-01T10:00:00Z", 4102444800, True, [], {}):
            with self.subTest(value=value):
                status, _, body = self.mint(self.admin, ["read:games"], expires=value)
                self.assertEqual((status, body["error"]), (400, "bad_request"))

    def test_a_leap_second_is_refused_and_says_so(self):
        status, _, body = self.mint(self.admin, ["read:games"], expires="2100-12-31T23:59:60Z")
        self.assertEqual((status, body["error"]), (400, "bad_request"))
        self.assertIn("leap second", body["message"])
        self.assertEqual(self.mint(self.admin, ["read:games"], expires="2100-12-31T23:59:59Z")[0], 201)

    def test_a_time_with_an_offset_is_the_same_moment_written_in_utc(self):
        body = self.minted(self.admin, ["read:games"], expires="2100-01-01T05:30:00.25+05:30")
        self.assertEqual(body["expires"], "2100-01-01T00:00:00.250000Z")
        body = self.minted(self.admin, ["read:games"], expires="2099-12-31T19:00:00-05:00")
        self.assertEqual(body["expires"], "2100-01-01T00:00:00Z")
        self.assertEqual(self.stored(body["id"]), datetime(2100, 1, 1, tzinfo=timezone.utc))

    def test_far_future_times_up_to_the_last_year_taken(self):
        # Ruling: before the year 9999 starts in UTC, so that every time zone can still write it out (the test
        # cluster's own zone is 13:45 ahead of UTC).
        body = self.minted(self.admin, ["read:games"], expires="9998-12-31T23:59:59.999999Z")
        self.assertEqual(self.whoami(body["token"])[2]["expires"], "9998-12-31T23:59:59.999999Z")
        self.assertEqual(self.listing(self.admin)[0], 200)
        for value in ("9999-01-01T00:00:00Z", "9998-12-31T23:59:59-00:01", "9999-12-31T23:59:59Z",
                      "9999-12-31T23:00:00-05:00", "0001-01-01T00:00:00+01:00"):
            with self.subTest(value=value):
                self.assertEqual(self.mint(self.admin, ["read:games"], expires=value)[0], 400)

    def test_an_expired_or_revoked_minter_is_refused_at_the_token_check(self):
        admin_id = self.admin_id
        old_id, old = self.make_token(["write:games", "mint:games"], minted_by=admin_id, expires_in=-DAY)
        gone_id, gone = self.make_token(["write:games", "mint:games"], minted_by=admin_id)
        self.revoke(gone_id)
        before = self.count_tokens()
        for secret in (old, gone):
            for answer in (self.mint(secret, ["read:games/x"]), self.listing(secret),
                           self.revoke_call(secret, self.org["id"])):
                self.assertEqual((answer[0], answer[2]["error"]), (401, "unauthorized"))
        self.assertEqual(self.count_tokens(), before)


class SecretTest(TokenCallsTestCase):
    """§3: "shown once when it is minted. Coffer stores only its SHA-256 hash"; §8: the log never holds a token."""

    def test_the_secret_is_in_the_mint_answer_only_and_only_its_hash_is_stored(self):
        status, headers, body = self.mint(self.admin, ["read:games"], label="Reader")
        self.assertEqual(status, 201)
        self.assertEqual(set(body), ENTRY_KEYS | {"token"})
        self.assertEqual(headers["cache-control"], "no-store")
        secret = body["token"]
        self.assertRegex(secret, r"^coffer_[A-Za-z0-9_-]{43}$")
        self.assertEqual(self.whoami(secret)[0], 200)
        (row,) = self.as_owner("select token_hash, row_to_json(tokens)::text from tokens where id = %s",
                               (body["id"],))
        self.assertEqual(bytes(row[0]), hashlib.sha256(secret.encode()).digest())
        self.assertNotIn(secret[7:19], row[1])
        status, _, listed = self.listing(self.admin)
        raw = json.dumps(listed)
        self.assertNotIn(secret[7:19], raw)
        self.assertNotIn(bytes(row[0]).hex()[:16], raw)
        for e in listed["tokens"]:
            self.assertEqual(set(e), ENTRY_KEYS)
        revoked = self.revoke_call(self.admin, body["id"])[2]
        self.assertEqual(set(revoked), ENTRY_KEYS)

    def test_the_mint_call_and_the_admin_token_command_make_secrets_the_same_way(self):
        # One code path: both go through tokens.insert, the one caller of tokens.new_secret.
        fixed = "coffer_" + "A" * 43
        with mock.patch.object(tokens, "new_secret", return_value=fixed):
            body = self.minted(self.admin, ["read:games"])
        self.assertEqual(body["token"], fixed)
        from coffer_service import admin_token
        fixed2 = "coffer_" + "B" * 43
        with mock.patch.object(tokens, "new_secret", return_value=fixed2):
            _, secret = admin_token.make(self.service_dsn, "Second operator")
        self.assertEqual(secret, fixed2)

    def test_the_log_line_names_the_caller_and_never_the_new_secret(self):
        org = self.organiser()
        with self.assertLogs("coffer", level="INFO") as logs:
            status, _, body = self.mint(org["token"], ["read:games/sheets/a"], label="Member")
            self.mint(org["token"], ["admin"], label="Sneaky")
            self.mint(org["token"], ["read:games/sheets/a"], label="bad\nlabel")
        lines = [r.getMessage() for r in logs.records]
        self.assertEqual(len(lines), 3, lines)
        self.assertRegex(lines[0], r'^POST /v1/tokens 201 token=%s label="Organiser" \d+ms$' % org["id"])
        self.assertRegex(lines[1], r'^POST /v1/tokens 403 token=%s label="Organiser" \d+ms$' % org["id"])
        self.assertRegex(lines[2], r'^POST /v1/tokens 400 token=%s label="Organiser" \d+ms$' % org["id"])
        everything = "\n".join(lines)
        self.assertNotIn(body["token"][7:19], everything)
        self.assertNotIn(org["token"][7:19], everything)


class ListTest(TokenCallsTestCase):
    """§3: "It can list and revoke only the tokens it minted. An admin sees and revokes all of them." §5: "Lists
    tokens without secrets, with scopes, expiry and revoked state". Paging and the entry: rulings in design.md §5."""

    def ids(self, by: str, query: str = "") -> List[str]:
        status, _, body = self.listing(by, query)
        assert status == 200, (status, body)
        return [e["id"] for e in body["tokens"]]

    def test_a_mint_token_sees_only_what_it_minted_and_an_admin_sees_all(self):
        org = self.organiser()
        other = self.organiser()
        mine = [self.minted(org["token"], ["read:games/sheets/a"])["id"] for _ in range(3)]
        theirs = self.minted(other["token"], ["read:games/sheets/b"])["id"]
        self.assertEqual(sorted(self.ids(org["token"])), sorted(mine))
        self.assertEqual(self.ids(other["token"]), [theirs])
        everything = self.ids(self.admin)
        self.assertEqual(sorted(everything), sorted(mine + [theirs, org["id"], other["id"], self.admin_id]))

    def test_newest_first_a_page_at_a_time(self):
        org = self.organiser()
        made = [self.minted(org["token"], ["read:games/sheets/a"])["id"] for _ in range(5)]
        status, _, first = self.listing(org["token"], "?limit=2")
        self.assertEqual([e["id"] for e in first["tokens"]], made[::-1][:2])
        _, _, second = self.listing(org["token"], f"?limit=2&before={first['next']}")
        _, _, third = self.listing(org["token"], f"?limit=2&before={second['next']}")
        self.assertEqual([e["id"] for e in second["tokens"] + third["tokens"]], made[::-1][2:])
        self.assertIsNone(third["next"])
        self.assertEqual(self.ids(org["token"]), made[::-1])                      # 100 by default
        self.assertIsNone(self.listing(org["token"], "?limit=5")[2]["next"])

    def test_tokens_made_in_one_instant_are_paged_by_id(self):
        # created_at is the transaction's time and may repeat: the id breaks the tie, so no page skips or repeats.
        stamp = "2026-11-28T10:00:00Z"
        rows = [tokens.new_id() for _ in range(5)]
        for i in rows:
            self.as_owner("insert into tokens (id, token_hash, label, scopes, minted_by, created_at) "
                          "values (%s, %s, 'same', '{read:games}', %s, %s)",
                          (i, hashlib.sha256(i.encode()).digest(), self.admin_id, stamp))
        seen, before = [], ""
        while True:
            _, _, page = self.listing(self.admin, "?limit=2" + before)
            seen += [e["id"] for e in page["tokens"]]
            if page["next"] is None:
                break
            before = f"&before={page['next']}"
        self.assertEqual(len(seen), len(set(seen)))
        self.assertEqual(sorted(seen), sorted(rows + [self.admin_id]))

    def test_a_bad_page_query_is_400_the_same_for_anothers_id_and_none(self):
        org = self.organiser()
        other = self.organiser()
        theirs = self.minted(other["token"], ["read:games/sheets/b"])["id"]
        answers = []
        for before in (theirs, other["id"], self.admin_id, "0123456789abcdef"):
            data = (f"GET /v1/tokens?before={before} HTTP/1.1\r\nHost: localhost\r\n"
                    f"Authorization: Bearer {org['token']}\r\n\r\n").encode()
            answers.append(raw_answer(self.port, data))
        self.assertIn(b" 400 ", answers[0][:20])
        self.assertEqual(len(set(answers)), 1, answers)
        for query in ("?limit=0", "?limit=1001", "?before=ABC", "?before=0123456789ABCDEF", "?limit=1&limit=2",
                      "?expand=1", "?before=1"):
            with self.subTest(query=query):
                self.assertEqual(self.listing(org["token"], query)[0], 400)
        self.assertEqual(self.listing(other["token"], f"?before={theirs}")[0], 200)
        self.assertEqual(self.listing(self.admin, "?limit=1000")[0], 200)

    def test_active_and_expires_follow_the_token_check_for_every_reason(self):
        # Ruling: "active" and the effective "expires" come from tokens.judge, the token check's own code. A listed
        # token with active true is accepted; one with active false is refused, whatever the reason.
        org_id, org = self.make_token(["write:games", "mint:games"], "Org", minted_by=self.admin_id,
                                      expires_in=2 * DAY)
        old_org_id, _ = self.make_token(["write:games", "mint:games"], "Old org", minted_by=self.admin_id,
                                        expires_in=-DAY)
        gone_org_id, _ = self.make_token(["write:games", "mint:games"], "Gone org", minted_by=self.admin_id)
        cases = {
            "good": self.make_token(["read:games"], minted_by=org_id, expires_in=5 * DAY),
            "revoked": self.make_token(["read:games"], minted_by=org_id),
            "expired": self.make_token(["read:games"], minted_by=org_id, expires_in=-DAY),
            "minter revoked": self.make_token(["read:games"], minted_by=gone_org_id),
            "minter expired": self.make_token(["read:games"], minted_by=old_org_id, expires_in=5 * DAY),
        }
        self.revoke(cases["revoked"][0])
        self.revoke(gone_org_id)
        entries = {e["id"]: e for e in self.listing(self.admin)[2]["tokens"]}
        org_expires = entries[org_id]["expires"]
        for why, (token_id, secret) in cases.items():
            with self.subTest(why=why):
                e = entries[token_id]
                status, _, me = self.whoami(secret)
                self.assertEqual(e["active"], why == "good")
                self.assertEqual(status, 200 if e["active"] else 401)
                if e["active"]:
                    self.assertEqual(me["expires"], e["expires"])
        self.assertEqual(entries[cases["good"][0]]["expires"], org_expires)            # capped by its minter
        self.assertIsNotNone(entries[cases["revoked"][0]]["revoked_at"])
        self.assertIsNone(entries[cases["minter revoked"][0]]["revoked_at"])           # dead through its minter
        self.assertEqual(entries[cases["minter expired"][0]]["expires"], entries[old_org_id]["expires"])
        # The organiser's own listing judges the same way.
        own = {e["id"]: e for e in self.listing(org)[2]["tokens"]}
        self.assertEqual(sorted(own), sorted([cases["good"][0], cases["revoked"][0], cases["expired"][0]]))
        for token_id, e in own.items():
            self.assertEqual(e, entries[token_id])


class RevokeTest(TokenCallsTestCase):
    """§3: "It can list and revoke only the tokens it minted. An admin sees and revokes all of them." §5: DELETE
    /v1/tokens/<id>. Rulings in design.md §5: 404 alike for another's token and none, 200 again for a revoked one."""

    def test_a_mint_token_revokes_what_it_minted_and_it_stops_at_once(self):
        org = self.organiser()
        member = self.minted(org["token"], ["read:games/sheets/a"], label="Member")
        self.assertEqual(self.whoami(member["token"])[0], 200)
        status, _, body = self.revoke_call(org["token"], member["id"])
        self.assertEqual(status, 200)
        self.assertEqual((body["id"], body["label"], body["active"]), (member["id"], "Member", False))
        self.assertIsNotNone(body["revoked_at"])
        self.assertEqual(self.whoami(member["token"])[0], 401)

    def test_not_yours_and_no_such_token_are_the_same_404(self):
        org = self.organiser()
        other = self.organiser()
        theirs = self.minted(other["token"], ["read:games/sheets/b"])
        sibling_ids = [theirs["id"], other["id"], org["id"], self.admin_id, "0123456789abcdef"]
        answers = []
        for token_id in sibling_ids:      # another's, another minter, itself, its own minter, none at all
            data = (f"DELETE /v1/tokens/{token_id} HTTP/1.1\r\nHost: localhost\r\n"
                    f"Authorization: Bearer {org['token']}\r\n\r\n").encode()
            answers.append(raw_answer(self.port, data))
        self.assertIn(b" 404 ", answers[0][:20])
        self.assertIn(b'"error":"not_found"', answers[0])
        self.assertEqual(len(set(answers)), 1, answers)
        self.assertEqual(self.as_owner("select count(*) from tokens where revoked_at is not null"), [(0,)])
        self.assertEqual(self.whoami(org["token"])[0], 200)
        self.assertEqual(self.revoke_call(other["token"], theirs["id"])[0], 200)       # its own minter may

    def test_revoking_twice_keeps_the_first_time(self):
        org = self.organiser()
        member = self.minted(org["token"], ["read:games/sheets/a"])
        first = self.revoke_call(org["token"], member["id"])[2]
        second = self.revoke_call(org["token"], member["id"])
        self.assertEqual(second[0], 200)
        self.assertEqual(second[2], first)
        self.assertEqual(self.revoke_call(self.admin, member["id"])[2], first)

    def test_an_admin_revokes_any_token_itself_included(self):
        org = self.organiser()
        member = self.minted(org["token"], ["read:games/sheets/a"])
        _, other_admin = self.make_token(["admin"], "Other operator")
        for token_id in (member["id"], org["id"]):
            self.assertEqual(self.revoke_call(other_admin, token_id)[0], 200)
        self.assertEqual(self.revoke_call(self.admin, self.admin_id)[0], 200)
        self.assertEqual(self.whoami(self.admin)[0], 401)
        self.assertEqual(self.whoami(other_admin)[0], 200)

    def test_revoking_a_minter_ends_every_token_it_minted_at_once(self):
        # §3: "When the minter is revoked or expires, every token it minted stops working at once."
        self.create("games/sheets")
        org = self.organiser()
        members = [self.minted(org["token"], [f"write:games/sheets/m{i}"]) for i in range(3)]
        admin_made = self.minted(self.admin, ["read:games"])
        for m in members:
            self.assertEqual(self.put(f"games/sheets/m{members.index(m)}", {}, token=m["token"], create=True)[0], 201)
        self.assertEqual(self.revoke_call(self.admin, org["id"])[0], 200)
        for i, m in enumerate(members):
            self.assertEqual(self.whoami(m["token"])[0], 401)
            self.assertEqual(self.put(f"games/sheets/x{i}", {}, token=m["token"], create=True)[0], 401)
        entries = {e["id"]: e for e in self.listing(self.admin)[2]["tokens"]}
        self.assertEqual([entries[m["id"]]["active"] for m in members], [False] * 3)
        self.assertEqual([entries[m["id"]]["revoked_at"] for m in members], [None] * 3)
        # "A token minted by an admin does not depend on that admin token."
        self.assertEqual(self.revoke_call(self.admin, self.admin_id)[0], 200)
        self.assertEqual(self.whoami(admin_made["token"])[0], 200)

    def test_revoking_changes_revoked_at_and_nothing_else(self):
        org = self.organiser()
        member = self.minted(org["token"], ["read:games/sheets/a"], expires="2100-01-01T00:00:00Z")
        columns = "id, token_hash, label, scopes, minted_by, created_at, expires_at"
        before = self.as_owner(f"select {columns}, revoked_at from tokens order by id")
        self.revoke_call(org["token"], member["id"])
        after = self.as_owner(f"select {columns}, revoked_at from tokens order by id")
        self.assertEqual([r[:-1] for r in after], [r[:-1] for r in before])
        self.assertEqual([r[0] for r in after if r[-1] is not None], [member["id"]])

    def test_a_malformed_id_is_400_before_the_token(self):
        for token_id in ("0123456789ABCDEF", "0123456789abcde", "0123456789abcdef0", "g123456789abcdef",
                         "0123456789abcde%66", "games/sheets"):
            with self.subTest(token_id=token_id):
                status, _, body = self.call("DELETE", "/v1/tokens/" + token_id)
                self.assertEqual((status, body["error"]), (400, "bad_request"))

    def test_the_other_methods_are_405(self):
        self.assertEqual(self.call("GET", "/v1/tokens/0123456789abcdef")[1]["allow"], "DELETE")
        self.assertEqual(self.call("PUT", "/v1/tokens")[1]["allow"], "GET, POST")
        self.assertEqual(self.call("DELETE", "/v1/tokens")[0], 405)


class InstancesTest(TokenCallsTestCase):
    """§8: the public instance "refuses any token with the admin scope (403 admin_not_served). Nothing else differs
    ... everything a mint, write or read token may do works." Here the test's own service is the public one, and a
    second instance on the same database serves admin."""

    serves_admin = False

    def setUp(self):
        super().setUp()
        settings = settings_module.parse({
            "database": self.service_dsn, "listen_address": "127.0.0.1", "listen_port": 0, "serves_admin": True,
            "pool_size": 2, "max_connections": 8})
        self.admin_port = self.start(settings).server_address[1]

    def test_an_admin_token_is_refused_on_every_token_call(self):
        org = self.minted(self.admin, ["write:games", "mint:games"], port=self.admin_port)
        before = self.count_tokens()
        for status, _, body in (self.mint(self.admin, ["read:games"]), self.listing(self.admin),
                                self.revoke_call(self.admin, org["id"]),
                                self.revoke_call(self.admin, "0123456789abcdef")):
            self.assertEqual((status, body["error"]), (403, "admin_not_served"))
        self.assertEqual(self.count_tokens(), before)
        self.assertIsNone(self.as_owner("select revoked_at from tokens where id = %s", (org["id"],))[0][0])

    def test_tokens_minted_on_the_admin_instance_work_on_the_public_one(self):
        self.create_on_admin("games/sheets")
        reader = self.minted(self.admin, ["read:games/sheets"], port=self.admin_port)
        org = self.minted(self.admin, ["write:games/sheets", "mint:games/sheets"], port=self.admin_port)
        self.assertEqual(self.whoami(reader["token"])[0], 200)
        self.assertEqual(self.call("GET", "/v1/docs/games/sheets", token=reader["token"])[0], 200)
        self.assertEqual(self.put("games/sheets/a", {}, token=reader["token"], create=True)[0], 403)
        # The mint token mints, lists and revokes on the public instance, within its scopes.
        member = self.minted(org["token"], ["write:games/sheets/alice"])
        self.assertEqual(self.put("games/sheets/alice", {"hp": 1}, token=member["token"], create=True)[0], 201)
        self.assertEqual([e["id"] for e in self.listing(org["token"])[2]["tokens"]], [member["id"]])
        self.assertEqual(self.mint(org["token"], ["admin"])[0], 403)
        self.assertEqual(self.mint(org["token"], ["mint:games/sheets/alice"])[0], 403)
        self.assertEqual(self.revoke_call(org["token"], member["id"])[0], 200)
        self.assertEqual(self.whoami(member["token"])[0], 401)
        # And the admin instance sees what the public one made.
        self.assertIn(member["id"], [e["id"] for e in self.listing(self.admin, port=self.admin_port)[2]["tokens"]])

    def create_on_admin(self, path: str) -> None:
        status, _, body = self.call("POST", "/v1/collections", token=self.admin, body={"path": path},
                                    port=self.admin_port)
        assert status == 201, (status, body)


if __name__ == "__main__":
    unittest.main()
