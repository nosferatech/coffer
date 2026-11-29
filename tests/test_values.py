"""Document values (design.md §2) and the in-memory limits (§5), without a database or a server."""
import json
import os
import random
import sys
import unittest
from decimal import Decimal

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from coffer_service import values  # noqa: E402
from coffer_service.limits import RateLimiter, SizeGuard  # noqa: E402

KiB = 1024
U = "\\" + "u"            # the start of a JSON \\u escape, built so that no tool turns it into the character


def doc(text: str, limit: int = 256 * KiB) -> str:
    return values.document(text.encode("utf-8"), limit)


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class DocumentTest(unittest.TestCase):
    """§2: "A document is one JSON object ... A string that contains the character \\u0000 is refused (400)", and the
    rulings recorded there for what Postgres cannot store or what has no settled meaning."""

    def assertRefused(self, text: str, message: str) -> None:
        with self.assertRaisesRegex(values.Refused, message):
            doc(text)

    def test_an_object_passes_and_its_text_is_kept_as_sent(self):
        text = '{ "b": [1, 2.50, {"c": null}], "a": "\\u00e9\\ud83d\\ude00 \\\\u0000" }'
        self.assertEqual(doc(text), text)

    def test_a_body_that_is_not_an_object_is_refused(self):
        for text in ("[]", '"x"', "1", "null", "true"):
            with self.subTest(text=text):
                self.assertRefused(text, "a document is a JSON object")

    def test_invalid_json_is_refused(self):
        for text in ("", "{", "{'a': 1}", '{"a": 1,}', '{"a": 01}', '{"a": "\x01"}', '{"a": 1} x'):
            with self.subTest(text=text):
                self.assertRefused(text, "not valid JSON")

    def test_nul_is_refused_in_values_keys_and_arrays(self):
        for text in ('{"a": "x\\u0000"}', '{"a\\u0000": 1}', '{"a": [["\\u0000"]]}', '{"a": {"b": "\\u0000"}}'):
            with self.subTest(text=text):
                self.assertRefused(text, "u0000")
        doc('{"a": "\\\\u0000"}')         # an escaped backslash followed by "u0000" is six ordinary characters

    def test_a_lone_surrogate_is_refused_and_a_pair_passes(self):
        for text in ('{"a": "\\ud800"}', '{"a": "\\udc00"}', '{"\\ud83d": 1}', '{"a": ["\\ude00\\ud83d"]}'):
            with self.subTest(text=text):
                self.assertRefused(text, "lone surrogate")
        doc('{"a": "\\ud83d\\ude00"}')

    def test_a_key_given_twice_is_refused_at_any_depth(self):
        for text in ('{"a": 1, "a": 1}', '{"x": [{"b": 1, "b": 2}]}'):
            with self.subTest(text=text):
                self.assertRefused(text, "key twice")
        doc('{"a": {"a": 1}, "b": [{"a": 1}, {"a": 2}]}')   # the same key in different objects

    def test_nan_and_infinity_are_refused(self):
        for text in ('{"a": NaN}', '{"a": Infinity}', '{"a": -Infinity}'):
            with self.subTest(text=text):
                self.assertRefused(text, "not JSON")

    def test_invalid_utf8_and_a_byte_order_mark_are_refused(self):
        for raw, message in ((b'{"a": "\xff"}', "UTF-8"), (b'{"a": "\xed\xa0\x80"}', "UTF-8"),
                             (b"\xef\xbb\xbf{}", "byte order mark"),
                             ('{"a": 1}'.encode("utf-16"), "UTF-8")):
            with self.subTest(raw=raw):
                with self.assertRaisesRegex(values.Refused, message):
                    values.document(raw, 256 * KiB)

    def test_nesting_deeper_than_100_levels_is_refused_and_100_passes(self):
        doc('{"a":' + "[" * 99 + "]" * 99 + "}")
        self.assertRefused('{"a":' + "[" * 100 + "]" * 100 + "}", "nested more than 100")
        self.assertRefused('{"a":' + '{"b":' * 100 + "1" + "}" * 101, "nested more than 100")
        doc('{"a": "' + "[" * 500 + '"}')            # brackets inside a string do not count

    def test_a_nesting_bomb_is_refused_before_it_is_parsed(self):
        # 200,000 levels in 400 KB: the parser would recurse into it; the depth is counted first.
        self.assertRefused("[" * 200000 + "]" * 200000, "nested more than 100")

    def test_an_unterminated_string_is_refused_in_time_linear_in_the_body(self):
        # A string that never ends, full of escaped quotes: the depth count used to retry the string pattern at every
        # quote, each time to the end of the body, so 128 KiB cost about 30 s and 256 KiB about two minutes of CPU,
        # holding the interpreter. Now it is refused at the first unterminated string. The bound (3 s for 128 KiB) is
        # ten times from both costs: the old scan took 30 s, the fixed one takes milliseconds.
        import time
        for raw in (b'{"a": "' + b'\\"' * (64 * KiB), b'{"a": "x", "b": "' + b'\\"' * (64 * KiB),
                    b'{"a": [' + b'"' + b'\\"' * (64 * KiB)):
            with self.subTest(start=raw[:16]):
                started = time.monotonic()
                with self.assertRaisesRegex(values.Refused, "not valid JSON"):
                    values.document(raw, 1024 * KiB)
                self.assertLess(time.monotonic() - started, 3)
        doc('{"a": "\\"[{", "b": ["\\\\", "]"]}')          # quotes and brackets inside strings still pass

    def test_numbers_postgres_numeric_cannot_hold_are_refused(self):
        # Measured on Postgres 18: 1e131071 and 1e-16383 are stored, one more digit either way is not.
        for text in ("1e131072", "1e-16384", "1" + "0" * 131072, "1.5e-16383", "-1e131072"):
            with self.subTest(text=text[:20]):
                with self.assertRaisesRegex(values.Refused, "too large or too precise"):
                    values.written_length(text)
        for text in ("1e131071", "1e-16383", "0e999999", "-1e131071"):
            with self.subTest(text=text):
                values.written_length(text)

    def test_a_numbers_written_length_is_computed_from_its_literal(self):
        cases = {"0": 1, "-0": 1, "-0.0": 3, "0e5": 1, "0.0e-3": 6, "7": 1, "1e3": 4, "1.5e3": 4, "1.50e-3": 7, "-12.5": 5,
                 "1e131071": 131072, "1e-16383": 16385, "123456789012345678901234567890": 30,
                 "1.7976931348623157e308": 309}
        for literal, length in cases.items():
            with self.subTest(literal=literal):
                self.assertEqual(values.written_length(literal), length)

    def test_a_document_counts_at_its_stored_length(self):
        # §2: the limit holds for the bytes sent and for the stored form, the text Postgres returns for the value:
        # its separators ", " and ": ", strings re-escaped as jsonb writes them, numbers written out in full.
        cases = {
            '{}': 2, '{"a":[]}': 9, '{"a":{}}': 9, '{"a":1}': 8, '{"a":1,"b":2}': 16, '{"a":[1,2,3]}': 16,
            '{ "a" :\n\t[ 1 , 2 ] }': 13, '{"a":true,"b":false,"c":null}': 34,
            '{"a":"%s00e9"}' % U: 11, '{"a":"é"}': 11, r'{"a":"\/"}': 10, r'{"a":"\n\t\r\b\f"}': 19,
            r'{"a":"\u0001"}': 15, r'{"a":"\u007f"}': 10, r'{"a":"\"\\"}': 13, r'{"\n":1}': 9,
            '{"a":"%sd83d%sde00"}' % (U, U): 13, '{"a":"%s2028"}' % U: 12, '{"a":"%s"}' % chr(0x1F600): 13,
            '{"a":-0}': 8, '{"a":-0.0}': 10, '{"a":1e3}': 11, '{"a":1.50e-3}': 14, '{"a":-12.5}': 12,
        }
        for text, length in cases.items():
            with self.subTest(text=text):
                self.assertEqual(values.parse(text.encode()).stored, length)

    def test_the_stored_form_and_the_bytes_sent_must_both_fit(self):
        # A compact array of zeros stores ", " for each ",": 262,141 bytes sent come back as 393,208.
        n = (256 * KiB - 10) // 2
        text = '{"a":[' + ",".join(["0"] * n) + "]}"
        self.assertEqual((len(text), values.parse(text.encode()).stored), (2 * n + 7, 3 * n + 7))
        with self.assertRaises(values.TooLarge):
            doc(text)
        stored = '{"a": [' + ", ".join(["0"] * 1000) + "]}"
        self.assertEqual(doc(stored, len(stored)), stored)              # the stored form, sent back, fits exactly
        with self.assertRaises(values.TooLarge):
            doc(stored, len(stored) - 1)
        spaced = '{"a":   1}'                                           # 10 bytes sent, 8 stored
        with self.assertRaises(values.TooLarge):
            doc(spaced, 9)
        # The 8-byte 1e131071 is stored as 131,072 digits: one fits in 256 KiB, two do not.
        doc('{"a": 1e131071}')
        with self.assertRaises(values.TooLarge):
            doc('{"a": 1e131071, "b": 1e131071}')
        doc('{"n": 1.7976931348623157e308, "m": -12345678901234567890.123456789}')   # large and fine

    def test_the_body_is_never_in_a_message(self):
        for text in ('{"secret": NaN}', '["secret"]', '{"secret": "\\u0000"}', '{"secret": 1, "secret": 2}'):
            with self.subTest(text=text):
                with self.assertRaises(values.Refused) as caught:
                    doc(text)
                self.assertNotIn("secret", str(caught.exception))

    def test_json_object_takes_the_same_rules_and_keeps_numbers_exact(self):
        self.assertEqual(values.json_object(b'{"path": "games"}'), {"path": "games"})
        for raw in (b'{"path": "a", "path": "b"}', b"[]", b"{", b'{"a": NaN}', b'{"a": "\\u0000"}'):
            with self.subTest(raw=raw):
                with self.assertRaises(values.Refused):
                    values.json_object(raw)
        value = values.json_object(b'{"a": 1.00000000000000000001, "b": ' + b"7" * 5000 + b"}")
        self.assertEqual(value["a"], Decimal("1.00000000000000000001"))
        self.assertEqual(value["b"], Decimal("7" * 5000))              # past Python 3.11's 4300-digit int limit

    def test_hostile_input_raises_only_the_parsers_own_refusals(self):
        # The parser carries the bodies of later calls too (mint, restore): nothing but Refused (and TooLarge for a
        # document) may come out of it, on every Python the service supports.
        rnd = random.Random(7)
        pieces = [b"{", b"}", b"[", b"]", b'"', b"\\", b"\\u", b"d800", b"0000", b":", b",", b"1e", b"9" * 5000,
                  b"-", b".", b"e999999999999999999999", b"NaN", b"Infinity", b"true", b"nul", b"\xff", b"\xed\xa0\x80",
                  b"\xef\xbb\xbf", b" ", b"\x00", b"\n", b'"k"', b"0" * 200, b"[" * 150]
        inputs = [b"", b"\x00", b"{" * 100000, b'{"a":' + b"9" * 20000 + b"}", b'{"a":1e999999999999999999999}',
                  b'{"a":-1e-999999999999999999999}', b'{"a":0e-99999999999999999999999}', "{\"\udc00\":1}".encode("utf-8", "surrogatepass")]
        for _ in range(3000):
            inputs.append(b"".join(rnd.choice(pieces) for _ in range(rnd.randint(1, 12))))
        for raw in inputs:
            try:
                values.document(raw, 256 * KiB)
            except (values.Refused, values.TooLarge):
                pass
            try:
                values.json_object(raw)
            except values.Refused:
                pass


class RateLimiterTest(unittest.TestCase):
    """§5: "A token may make 30 writes a minute ... counted in memory; more get 429 with Retry-After", in a sliding
    window of 60 seconds."""

    def setUp(self):
        self.clock = FakeClock()
        self.limiter = RateLimiter(3, clock=self.clock)

    def test_up_to_the_limit_pass_and_the_next_is_refused_with_the_wait(self):
        for _ in range(3):
            self.assertIsNone(self.limiter.take("t"))
            self.clock.now += 10
        self.assertEqual(self.limiter.take("t"), 30)        # the first write leaves the window at +60

    def test_the_window_slides(self):
        self.limiter.take("t")
        self.clock.now += 30
        self.limiter.take("t")
        self.limiter.take("t")
        self.assertEqual(self.limiter.take("t"), 30)
        self.clock.now += 30                                 # the first is out of the window, the others are not
        self.assertIsNone(self.limiter.take("t"))
        self.assertEqual(self.limiter.take("t"), 30)
        self.clock.now += 29.5
        self.assertEqual(self.limiter.take("t"), 1)          # 0.5 s left, rounded up: never 0
        self.clock.now += 0.5
        self.assertIsNone(self.limiter.take("t"))

    def test_tokens_are_counted_apart(self):
        for _ in range(3):
            self.limiter.take("a")
        self.assertIsNotNone(self.limiter.take("a"))
        self.assertIsNone(self.limiter.take("b"))

    def test_a_refusal_counts_nothing(self):
        for _ in range(3):
            self.limiter.take("t")
        for _ in range(5):
            self.assertIsNotNone(self.limiter.take("t"))
        self.clock.now += 60
        for _ in range(3):
            self.assertIsNone(self.limiter.take("t"))

    def test_without_record_nothing_is_counted(self):
        for _ in range(10):
            self.assertIsNone(self.limiter.take("t", record=False))
        for _ in range(3):
            self.assertIsNone(self.limiter.take("t"))
        self.assertIsNotNone(self.limiter.take("t"))

    def test_several_writes_fit_all_or_none(self):
        # For a restore (step 4): "a restore that would pass the limit is refused whole".
        self.assertIsNone(self.limiter.take("t", 2))
        self.assertIsNotNone(self.limiter.take("t", 2))
        self.assertIsNone(self.limiter.take("t", 1))
        self.assertEqual(self.limiter.take("t", 4), 60)


class SizeGuardTest(unittest.TestCase):
    """§5: "When the database is larger than a set size (1 GiB by default, checked at most once a minute)"."""

    def test_measured_at_most_once_a_minute_and_over_only_when_larger(self):
        clock, sizes = FakeClock(), []
        size = [100]

        def measure():
            sizes.append(size[0])
            return size[0]
        guard = SizeGuard(100, measure, clock=clock)
        self.assertFalse(guard.over())                       # equal to the limit is not larger
        size[0] = 101
        clock.now += 59
        self.assertFalse(guard.over())                       # not measured again yet
        clock.now += 1
        self.assertTrue(guard.over())
        self.assertEqual(sizes, [100, 101])


if __name__ == "__main__":
    unittest.main()
