"""Tokens (design.md §3): their form, how they are stored, and the rule that decides whether one is good."""
import base64
import hashlib
import unittest
from datetime import datetime, timedelta, timezone

from harness import DAY, DbTestCase  # noqa: F401  (harness puts the repository on sys.path)

from coffer_service import tokens  # noqa: E402
from coffer_service.tokens import Refused, Row, Token, judge  # noqa: E402

NOW = datetime(2026, 11, 28, 10, 0, tzinfo=timezone.utc)
PAST, FUTURE, LATER = NOW - DAY, NOW + DAY, NOW + 2 * DAY


def row(id, scopes=("read:games",), minted_by=None, expires_at=None, revoked_at=None):
    return Row(id, f"label {id}", tuple(scopes), minted_by, expires_at, revoked_at)


ADMIN = row("a", ("admin",))
MINTER = row("m", ("write:games", "mint:games"), minted_by="a")


class FormTest(unittest.TestCase):
    def test_a_new_secret_is_coffer_and_43_characters_of_32_random_bytes(self):
        # §3: "A token is coffer_ followed by 43 random characters (32 random bytes)"
        secret = tokens.new_secret()
        self.assertRegex(secret, r"^coffer_[A-Za-z0-9_-]{43}$")
        self.assertEqual(len(base64.urlsafe_b64decode(secret[len("coffer_"):] + "=")), 32)
        self.assertNotEqual(secret, tokens.new_secret())

    def test_a_token_id_is_random(self):
        # §3: "a random id (the handle used to list and revoke it)"
        self.assertRegex(tokens.new_id(), r"^[0-9a-f]{16}$")
        self.assertNotEqual(tokens.new_id(), tokens.new_id())

    def test_the_header_must_hold_a_bearer_coffer_token(self):
        # §3: "It is sent as Authorization: Bearer <token>"; a missing or malformed one gets 401.
        good = tokens.new_secret()
        self.assertEqual(tokens.from_header("Bearer " + good), (good, None))
        self.assertEqual(tokens.from_header("bearer " + good), (good, None))     # RFC 6750: the scheme's case
        self.assertEqual(tokens.from_header(None), (None, tokens.MISSING))
        for value in ("", "Bearer", "Bearer ", good, "Basic " + good, "Bearer " + good[:-1], "Bearer " + good + "A",
                      "Bearer " + good.replace("coffer_", "Coffer_"), "Bearer " + good[:-1] + "=",
                      "Bearer " + good[:-1] + "+", "Bearer " + good + " extra", "Bearer\t" + good,
                      "Token " + good):
            with self.subTest(value=value):
                self.assertEqual(tokens.from_header(value), (None, tokens.MALFORMED))


class JudgeTest(unittest.TestCase):
    """`judge` is pure: each case below is a token row, the rows of its minters, and a fixed time."""

    def assertGood(self, verdict, expires):
        self.assertIsInstance(verdict, Token, verdict)
        self.assertEqual(verdict.expires, expires)

    def assertRefused(self, verdict, reason):
        self.assertIsInstance(verdict, Refused, verdict)
        self.assertEqual(verdict.reason, reason)

    def test_a_token_without_expiry_or_revocation_is_good(self):
        self.assertGood(judge([ADMIN], NOW), None)
        self.assertEqual(judge([ADMIN], NOW), Token("a", "label a", ("admin",), None))

    def test_expired_and_revoked_tokens_are_refused(self):
        # §3: "A missing, unknown, expired or revoked token gets 401."
        self.assertRefused(judge([row("t", expires_at=PAST)], NOW), tokens.EXPIRED)
        self.assertRefused(judge([row("t", expires_at=NOW)], NOW), tokens.EXPIRED)
        self.assertGood(judge([row("t", expires_at=FUTURE)], NOW), FUTURE)
        self.assertRefused(judge([row("t", revoked_at=PAST)], NOW), tokens.REVOKED)
        self.assertRefused(judge([], NOW), tokens.UNKNOWN)

    def test_a_token_minted_by_a_mint_token_stops_when_its_minter_is_revoked(self):
        # §3: "When the minter is revoked or expires, every token it minted stops working at once."
        minter = row("m", ("write:games", "mint:games"), minted_by="a", revoked_at=PAST)
        self.assertRefused(judge([row("t", minted_by="m"), minter, ADMIN], NOW), tokens.MINTER_REVOKED)
        self.assertGood(judge([row("t", minted_by="m"), MINTER, ADMIN], NOW), None)

    def test_a_token_minted_by_a_mint_token_stops_when_its_minter_expires(self):
        minter = row("m", ("mint:games",), minted_by="a", expires_at=PAST)
        self.assertRefused(judge([row("t", minted_by="m", expires_at=FUTURE), minter, ADMIN], NOW),
                           tokens.MINTER_EXPIRED)

    def test_the_effective_expiry_is_the_earlier_of_the_token_and_its_mint_minter(self):
        # §3: "whoami and the token list report this effective expiry."
        minter = row("m", ("mint:games",), minted_by="a", expires_at=FUTURE)
        self.assertGood(judge([row("t", minted_by="m", expires_at=LATER), minter, ADMIN], NOW), FUTURE)
        self.assertGood(judge([row("t", minted_by="m"), minter, ADMIN], NOW), FUTURE)
        early = NOW + timedelta(hours=1)
        self.assertGood(judge([row("t", minted_by="m", expires_at=early), minter, ADMIN], NOW), early)
        self.assertGood(judge([row("t", minted_by="m", expires_at=FUTURE), MINTER, ADMIN], NOW), FUTURE)

    def test_a_token_minted_by_an_admin_does_not_depend_on_it(self):
        # §3: "A token minted by an admin does not depend on that admin token."
        revoked_admin = row("a", ("admin",), revoked_at=PAST, expires_at=PAST)
        self.assertGood(judge([row("t", minted_by="a"), revoked_admin], NOW), None)
        self.assertGood(judge([row("t", minted_by="a", expires_at=LATER), revoked_admin], NOW), LATER)
        # A mint token minted by that admin is not bound by it either, nor are the tokens it mints.
        self.assertGood(judge([row("t", minted_by="m"), MINTER, revoked_admin], NOW), None)

    def test_a_minter_holding_admin_and_mint_counts_as_an_admin(self):
        both = row("b", ("admin", "mint:games"), revoked_at=PAST)
        self.assertGood(judge([row("t", minted_by="b"), both], NOW), None)

    def test_a_minter_holding_neither_admin_nor_mint_still_binds_its_tokens(self):
        # The API never lets such a token mint (§3); if a row says it did, the token fails closed with its minter.
        reader = row("r", ("read:games",), minted_by="a", revoked_at=PAST)
        self.assertRefused(judge([row("t", minted_by="r"), reader, ADMIN], NOW), tokens.MINTER_REVOKED)

    def test_a_refused_token_still_carries_its_effective_expiry(self):
        # A listing shows the effective expiry of every token, refused ones too, from this one judgement (§5).
        minter = row("m", ("mint:games",), minted_by="a", expires_at=FUTURE, revoked_at=PAST)
        self.assertEqual(judge([row("t", minted_by="m", expires_at=LATER), minter, ADMIN], NOW),
                         Refused(tokens.MINTER_REVOKED, row("t", minted_by="m", expires_at=LATER), FUTURE))
        revoked = row("t", minted_by="m", expires_at=LATER, revoked_at=PAST)
        self.assertEqual(judge([revoked, minter, ADMIN], NOW), Refused(tokens.REVOKED, revoked, FUTURE))
        expired = row("t", expires_at=PAST)
        self.assertEqual(judge([expired], NOW), Refused(tokens.EXPIRED, expired, PAST))

    def test_the_first_reason_met_is_the_one_given(self):
        gone = row("m", ("mint:games",), minted_by="a", revoked_at=PAST, expires_at=PAST)
        self.assertRefused(judge([row("t", minted_by="m", revoked_at=PAST), gone, ADMIN], NOW), tokens.REVOKED)
        self.assertRefused(judge([row("t", minted_by="m", expires_at=PAST), gone, ADMIN], NOW),
                           tokens.MINTER_REVOKED)
        self.assertRefused(judge([row("t", minted_by="m"), gone, row("x")], NOW), tokens.MINTER_REVOKED)

    def test_a_chain_that_does_not_reach_an_admin_or_a_server_made_token_is_refused(self):
        self.assertRefused(judge([row("t", minted_by="m")], NOW), tokens.BROKEN_CHAIN)
        self.assertRefused(judge([row("t", minted_by="m"), MINTER], NOW), tokens.BROKEN_CHAIN)
        self.assertRefused(judge([row("t", minted_by="m"), row("x", ("mint:games",))], NOW), tokens.BROKEN_CHAIN)
        self.assertGood(judge([row("t", minted_by="m"), row("m", ("mint:games",))], NOW), None)


class StoredTokenTest(DbTestCase):
    def test_only_the_hash_of_the_secret_is_stored(self):
        # §3: "Coffer stores only its SHA-256 hash"
        token_id, secret = self.make_token(["read:games"], "Alice's sheet")
        (stored,) = self.as_owner("select token_hash, row_to_json(tokens)::text from tokens where id = %s",
                                  (token_id,))
        self.assertEqual(bytes(stored[0]), hashlib.sha256(secret.encode()).digest())
        self.assertNotIn(secret[len("coffer_"):], stored[1])
        self.assertNotIn(secret[len("coffer_"):len("coffer_") + 12], stored[1])

    def test_check_finds_a_stored_token_by_its_hash_and_judges_it(self):
        import psycopg
        good_id, good = self.make_token(["read:games"], expires_in=DAY)
        _, old = self.make_token(["read:games"], expires_in=-DAY)
        with psycopg.connect(self.service_dsn, autocommit=True) as conn:
            verdict = tokens.check(conn, good)
            self.assertIsInstance(verdict, Token)
            self.assertEqual(verdict.id, good_id)
            self.assertEqual(tokens.check(conn, old).reason, tokens.EXPIRED)
            self.assertEqual(tokens.check(conn, tokens.new_secret()), Refused(tokens.UNKNOWN))

    def test_create_refuses_bad_labels_and_scopes(self):
        for label, scopes in (("", ["admin"]), (" padded", ["admin"]), ("x" * 201, ["admin"]),
                              ("line\nbreak", ["admin"]), ("del\x7f", ["admin"]),
                              ("next\x85line", ["admin"]), ("csi\x9b", ["admin"]),    # C1 control characters
                              ("line\u2028separator", ["admin"]), ("para\u2029separator", ["admin"]),
                              # Unicode format characters (category Cf): bidirectional overrides and isolates,
                              # zero-width characters, the soft hyphen, the byte order mark.
                              ("Operator\u202e", ["admin"]), ("\u2066Operator\u2069", ["admin"]),
                              ("Oper\u200bator", ["admin"]), ("Oper\u200dator", ["admin"]),
                              ("Oper\u00adator", ["admin"]), ("\ufeffOperator", ["admin"]),
                              ("Oper\u200eator", ["admin"]), ("ok", []), ("ok", ["read:Games"]), ("ok", ["root"])):
            with self.subTest(label=label, scopes=scopes):
                with self.assertRaises(ValueError):
                    self.make_token(scopes, label)
        self.make_token(["read:games", "write:games/sheets/alice"], "Zażółć gęślą jaźń " + "x" * 182)
        for label in ("Alice's sheet", "Ελένη και Ζωή", "日本語のラベル", "Émile — page 2"):
            self.assertTrue(tokens.valid_label(label), label)
        self.assertEqual(self.as_owner("select count(*) from tokens"), [(1,)])


if __name__ == "__main__":
    unittest.main()
