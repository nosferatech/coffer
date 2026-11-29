"""Concurrency (design.md §4): the version check and its race, the locks between document writes and drops, and the
advisory lock between collection creations. Each race is run for real against the database, and where a transaction
can be held open from the test, also in a fixed order."""
import queue
import re
import threading
import time
import unittest
from datetime import timezone
from typing import Any, Callable, List, Tuple
from unittest import mock

import psycopg

from harness import SERVICE, DocsTestCase

WAIT = 30  # seconds; bounds a hang, never measures speed


class RaceTestCase(DocsTestCase):
    pool_size = 8
    max_connections = 32

    def in_thread(self, fn: Callable[[], Any]) -> "queue.Queue[Any]":
        """Run `fn` on a thread of its own; its result (or exception) arrives on the returned queue."""
        out: "queue.Queue[Any]" = queue.Queue()

        def run():
            try:
                out.put(fn())
            except BaseException as e:      # noqa: B902 (handed to the test)
                out.put(e)
        threading.Thread(target=run, daemon=True).start()
        return out

    def result(self, q: "queue.Queue[Any]") -> Any:
        try:
            value = q.get(timeout=WAIT)
        except queue.Empty:
            raise AssertionError(f"a request did not finish within {WAIT}s") from None
        if isinstance(value, BaseException):
            raise value
        return value

    def lock_waiters(self) -> int:
        # As the superuser: pg_stat_activity hides other roles' wait events from anyone else.
        return self.cluster.sql(self.dbname, "select count(*) from pg_stat_activity where datname = current_database() "
                                f"and usename = '{SERVICE}' and wait_event_type = 'Lock'")[0][0]

    def wait_for_waiters(self, n: int) -> None:
        """Until `n` of the service's sessions wait on a lock: the requests have reached the point under test."""
        deadline = time.monotonic() + WAIT
        while self.lock_waiters() < n:
            if time.monotonic() > deadline:
                raise AssertionError(f"{n} service sessions were not waiting on a lock within {WAIT}s")
            time.sleep(0.01)

    def held(self) -> psycopg.Connection:
        """A connection of the owner with a transaction open (not autocommit)."""
        conn = psycopg.connect(self.owner_dsn)
        self.addCleanup(conn.close)
        return conn


class VersionRaceTest(RaceTestCase):
    """§4: "The database enforces the check: the version number is part of the primary key, so of two saves racing to
    the same number one fails, and the loser gets 412." """

    def setUp(self):
        super().setUp()
        self.create("games")

    def race(self, requests: List[Callable[[], Tuple[int, Any, Any]]]) -> List[Tuple[int, Any, Any]]:
        barrier = threading.Barrier(len(requests))

        def go(fn):
            def run():
                barrier.wait(WAIT)
                return fn()
            return run
        queues = [self.in_thread(go(fn)) for fn in requests]
        return [self.result(q) for q in queues]

    def test_writers_racing_from_one_version_exactly_one_wins_each_round(self):
        etag = self.created("games/a", {"round": 0})
        rounds, writers, won = 40, 4, []
        for r in range(1, rounds + 1):
            answers = self.race([lambda w=w: self.put("games/a", {"round": r, "writer": w}, etag=etag)
                                 for w in range(writers)])
            statuses = sorted(a[0] for a in answers)
            self.assertEqual(statuses, [200] + [412] * (writers - 1), (r, answers))
            winner = next(a[2] for a in answers if a[0] == 200)
            for status, _, body in answers:
                if status == 412:
                    self.assertEqual(body["current"]["etag"], winner["etag"])
            etag = winner["etag"]
            won.append(winner["version"])
        self.assertEqual(won, list(range(2, rounds + 2)))
        self.assertEqual(self.as_owner("select count(*), count(distinct version), max(version) from versions"),
                         [(rounds + 1, rounds + 1, rounds + 1)])

    def test_creators_racing_one_wins_and_a_delete_racing_a_put_one_wins(self):
        for r in range(20):
            answers = self.race([lambda: self.put(f"games/n{r}", {"w": 1}, create=True),
                                 lambda: self.put(f"games/n{r}", {"w": 2}, create=True)])
            self.assertEqual(sorted(a[0] for a in answers), [201, 412], answers)
            etag = next(a[2]["etag"] for a in answers if a[0] == 201)
            answers = self.race([lambda: self.delete(f"games/n{r}", etag),
                                 lambda: self.put(f"games/n{r}", {"w": 3}, etag=etag)])
            self.assertEqual(sorted(a[0] for a in answers), [200, 412], answers)
        self.assertEqual(self.as_owner("select count(*) from versions"), [(40,)])

    def test_a_put_that_loses_to_a_transaction_held_open_gets_412_with_the_winner(self):
        # In a fixed order: another transaction has added version 2 and not committed; the put read version 1,
        # names it, and tries to add 2. It waits on the key, and when the other commits it loses with 412.
        etag = self.created("games/a", {"n": 1})
        other = self.held()
        other.execute("insert into versions (path, version, write_id, body, kind, token_id, writer) values "
                      "('games/a', 2, 'abcdef01', '{\"n\": \"other\"}', 'put', %s, 'Other')", (self.admin_id,))
        q = self.in_thread(lambda: self.put("games/a", {"n": "mine"}, etag=etag))
        self.wait_for_waiters(1)
        other.commit()
        status, _, body = self.result(q)
        self.assertEqual((status, body["error"]), (412, "version_conflict"))
        self.assertEqual((body["current"]["etag"], body["current"]["writer"]), ("2-abcdef01", "Other"))
        self.assertEqual(self.get("games/a")[2]["body"], {"n": "other"})

    def test_a_put_waiting_on_a_transaction_that_rolls_back_goes_through(self):
        etag = self.created("games/a", {"n": 1})
        other = self.held()
        other.execute("insert into versions (path, version, write_id, body, kind, token_id, writer) values "
                      "('games/a', 2, 'abcdef01', '{}', 'put', %s, 'Other')", (self.admin_id,))
        q = self.in_thread(lambda: self.put("games/a", {"n": "mine"}, etag=etag))
        self.wait_for_waiters(1)
        other.rollback()
        status, _, body = self.result(q)
        self.assertEqual((status, body["version"]), (200, 2))
        self.assertEqual(self.get("games/a")[2]["body"], {"n": "mine"})


class DropRaceTest(RaceTestCase):
    """§4: "A document write reads its collection's row with a shared lock and checks the dropped mark on the row that
    read returned; a drop or undrop takes the row exclusively. So a write cannot slip into a collection that is
    being dropped." """

    def setUp(self):
        super().setUp()
        self.create("games")
        self.etag = self.created("games/a", {"n": 1})

    def test_a_write_waits_for_a_drop_in_progress_and_then_sees_it(self):
        drop = self.held()
        drop.execute("update collections set dropped_at = now() where path = 'games'")
        q = self.in_thread(lambda: self.put("games/a", {"n": 2}, etag=self.etag))
        self.wait_for_waiters(1)
        drop.commit()
        status, _, body = self.result(q)
        self.assertEqual((status, body["error"]), (404, "collection_dropped"))
        self.assertEqual(self.as_owner("select count(*) from versions"), [(1,)])

    def test_a_write_waiting_on_a_drop_that_is_undone_goes_through(self):
        drop = self.held()
        drop.execute("update collections set dropped_at = now() where path = 'games'")
        q = self.in_thread(lambda: self.put("games/a", {"n": 2}, etag=self.etag))
        self.wait_for_waiters(1)
        drop.rollback()
        self.assertEqual(self.result(q)[0], 200)

    def test_a_drop_waits_for_a_write_in_progress(self):
        # The write is held after it has read its collection (a lock on versions stops its insert); the drop must
        # then wait for it, and when it is let go the write lands first and the drop after.
        gate = self.held()
        gate.execute("lock table versions in share mode")
        write = self.in_thread(lambda: self.put("games/a", {"n": 2}, etag=self.etag))
        self.wait_for_waiters(1)
        drop = self.in_thread(lambda: self.call("DELETE", "/v1/collections/games", token=self.admin))
        self.wait_for_waiters(2)
        gate.commit()
        self.assertEqual(self.result(write)[0], 200)
        self.assertEqual(self.result(drop)[0], 200)
        self.assertEqual(self.as_owner("select v.written_at < c.dropped_at from versions v, collections c "
                                       "where v.version = 2"), [(True,)])

    def test_a_drop_waiting_on_another_drop_then_sees_it(self):
        # A drop reads the row FOR UPDATE and judges the row that read returned: of two drops at once, the second
        # answers collection_dropped, as a drop of a dropped collection does (§5).
        other = self.held()
        other.execute("update collections set dropped_at = now() where path = 'games'")
        q = self.in_thread(lambda: self.call("DELETE", "/v1/collections/games", token=self.admin))
        self.wait_for_waiters(1)
        other.commit()
        status, _, body = self.result(q)
        self.assertEqual((status, body["error"]), (404, "collection_dropped"))

    def test_an_undrop_waiting_on_another_undrop_then_sees_it(self):
        self.drop("games")
        other = self.held()
        other.execute("update collections set dropped_at = null where path = 'games'")
        q = self.in_thread(lambda: self.call("POST", "/v1/collections/games/undrop", token=self.admin))
        self.wait_for_waiters(1)
        other.commit()
        status, _, body = self.result(q)
        self.assertEqual((status, body["error"]), (409, "not_dropped"))

    def test_writes_racing_drops_never_fail_and_never_land_in_a_dropped_collection(self):
        for r in range(15):
            etag = self.get("games/a")[2]["etag"]
            q_write = self.in_thread(lambda: self.put("games/a", {"r": r}, etag=etag))
            q_drop = self.in_thread(lambda: self.call("DELETE", "/v1/collections/games", token=self.admin))
            status, _, body = self.result(q_write)
            self.assertIn((status, body.get("error")), ((200, None), (404, "collection_dropped")))
            self.assertEqual(self.result(q_drop)[0], 200)
            self.assertEqual(self.call("POST", "/v1/collections/games/undrop", token=self.admin)[0], 200)


class CreateRaceTest(RaceTestCase):
    """§4: "Creating a collection takes one advisory lock shared by all creations ..., so two creations cannot both
    pass the prefix check"; §2: "No collection path is a prefix of another"."""

    def create_answer(self, path):
        return self.call("POST", "/v1/collections", token=self.admin, body={"path": path})

    def held_creations(self, a: str, b: str) -> List[Tuple[int, Any, Any]]:
        # A share lock on collections lets the prefix check read but stops the insert: without the advisory lock
        # both creations would pass the check, wait at their inserts, and both go in when it is let go.
        gate = self.held()
        gate.execute("lock table collections in share mode")
        first = self.in_thread(lambda: self.create_answer(a))
        self.wait_for_waiters(1)
        second = self.in_thread(lambda: self.create_answer(b))
        self.wait_for_waiters(2)
        gate.commit()
        return [self.result(first), self.result(second)]

    def test_two_creations_of_nested_paths_one_wins(self):
        answers = self.held_creations("games", "games/sheets")
        self.assertEqual([a[0] for a in answers], [201, 409])
        self.assertEqual(answers[1][2]["collection"], "games")
        self.assertEqual(self.as_owner("select path from collections"), [("games",)])

    def test_two_creations_of_the_same_path_one_wins(self):
        answers = self.held_creations("games", "games")
        self.assertEqual([a[0] for a in answers], [201, 409])

    def test_creations_of_unrelated_paths_both_go_in(self):
        answers = self.held_creations("games", "notes")
        self.assertEqual([a[0] for a in answers], [201, 201])

    def test_a_creation_racing_a_row_inserted_in_sql_is_409(self):
        # An admin's insert in SQL takes no advisory lock; the primary key then stops the second row, and the
        # creation that loses answers 409, not 500.
        other = self.held()
        other.execute("insert into collections (path) values ('games')")
        q = self.in_thread(lambda: self.create_answer("games"))
        self.wait_for_waiters(1)
        other.commit()
        status, _, body = self.result(q)
        self.assertEqual((status, body["error"], body["collection"]), (409, "collection_clash", "games"))

    def test_creations_racing_for_real_never_nest(self):
        for r in range(15):
            q1 = self.in_thread(lambda: self.create_answer(f"r{r}"))
            q2 = self.in_thread(lambda: self.create_answer(f"r{r}/x"))
            self.assertEqual(sorted([self.result(q1)[0], self.result(q2)[0]]), [201, 409])


class TokenRaceTest(RaceTestCase):
    """Minting and revoking at once (design.md §3, and the rulings there): the mint locks the rows of its minter's
    chain FOR SHARE and judges the minter again, so a token is never minted by a minter whose revocation committed
    first; share locks never wait for each other and a revocation locks one row, so nothing here can deadlock."""

    def setUp(self):
        super().setUp()
        self.org_id, self.org = self.make_token(["write:games", "mint:games"], "Organiser", minted_by=self.admin_id)

    def mint(self, secret: str, scopes=("read:games/a",)) -> Tuple[int, Any, Any]:
        return self.call("POST", "/v1/tokens", token=secret, body={"label": "Raced", "scopes": list(scopes)})

    def revoke_call(self, secret: str, token_id: str) -> Tuple[int, Any, Any]:
        return self.call("DELETE", "/v1/tokens/" + token_id, token=secret)

    def count(self) -> int:
        return self.as_owner("select count(*) from tokens")[0][0]

    def assert_no_transaction_left_open(self) -> None:
        # As the superuser: pg_stat_activity hides other roles' states from anyone else.
        self.assertEqual(self.cluster.sql(self.dbname, "select count(*) from pg_stat_activity where "
                                          f"usename = '{SERVICE}' and state like 'idle in transaction%'"), [(0,)])

    def held_revocation(self, token_id: str) -> psycopg.Connection:
        held = self.held()
        held.execute("update tokens set revoked_at = now() where id = %s", (token_id,))
        return held

    def test_a_mint_waits_for_a_revocation_of_its_admin_minter_and_is_then_refused(self):
        # The case the lock exists for: what an admin mints does not depend on it, so the judge at use time would
        # not catch a token minted after the admin's revocation committed.
        before = self.count()
        held = self.held_revocation(self.admin_id)
        q = self.in_thread(lambda: self.mint(self.admin))
        self.wait_for_waiters(1)
        held.commit()
        status, _, body = self.result(q)
        self.assertEqual((status, body["error"]), (401, "unauthorized"))
        self.assertEqual(self.count(), before)
        self.assert_no_transaction_left_open()

    def test_a_mint_waits_for_a_revocation_of_its_mint_minter_and_is_then_refused(self):
        before = self.count()
        held = self.held_revocation(self.org_id)
        q = self.in_thread(lambda: self.mint(self.org))
        self.wait_for_waiters(1)
        held.commit()
        self.assertEqual(self.result(q)[0], 401)
        self.assertEqual(self.count(), before)

    def test_a_mint_waiting_on_a_revocation_that_rolls_back_goes_through(self):
        for minter in (self.admin, self.org):
            held = self.held_revocation(self.admin_id if minter == self.admin else self.org_id)
            q = self.in_thread(lambda: self.mint(minter))
            self.wait_for_waiters(1)
            held.rollback()
            status, _, body = self.result(q)
            self.assertEqual(status, 201)
            self.assertEqual(self.call("GET", "/v1/whoami", token=body["token"])[0], 200)

    def test_every_minter_the_chain_depends_on_is_locked(self):
        # A chain of rows the API never writes (a mint token minted by a mint token), as a test or an operator's SQL
        # could leave it: the token depends on both minters (§3), so a held revocation of the upper one is waited
        # for too.
        sub_id, sub = self.make_token(["write:games", "mint:games"], minted_by=self.org_id)
        held = self.held_revocation(self.org_id)
        q = self.in_thread(lambda: self.mint(sub))
        self.wait_for_waiters(1)
        held.commit()
        self.assertEqual(self.result(q)[0], 401)

    def test_a_mint_takes_no_lock_on_the_admin_that_minted_its_minter(self):
        # The chain the mint locks stops where judge's does, at the first minter holding admin: the organiser's
        # tokens do not depend on that admin, so a revocation of it held open does not hold up their mints.
        held = self.held_revocation(self.admin_id)
        q = self.in_thread(lambda: self.mint(self.org))
        try:
            status = q.get(timeout=10)
        finally:
            held.rollback()
        self.assertNotIsInstance(status, BaseException)
        self.assertEqual(status[0], 201)

    def test_mints_begun_while_a_revocation_waits_are_not_dated_after_it(self):
        # The reviewer's scenario: a mint in progress holds its share lock on the minter's row; a revocation waits
        # for it; more mints by the same minter begin meanwhile and commit first. The revocation takes the row before
        # it reads the clock, so revoked_at is later than every token minted ahead of it; and from the moment it
        # commits, every token a mint minter made stops working, and no mint by it succeeds.
        for minter_id, secret in ((self.org_id, self.org), (self.admin_id, self.admin)):
            with self.subTest(minter="mint" if minter_id == self.org_id else "admin"):
                _, other_admin = self.make_token(["admin"], "Other operator")
                held = self.held()
                held.execute("select id from tokens where id = %s for share", (minter_id,))
                revocation = self.in_thread(lambda: self.revoke_call(other_admin, minter_id))
                self.wait_for_waiters(1)
                late = [self.mint(secret) for _ in range(3)]
                self.assertEqual([a[0] for a in late], [201] * 3)        # they overtook the waiting revocation
                held.commit()
                self.assertEqual(self.result(revocation)[0], 200)
                rows = self.as_owner("select t.created_at <= m.revoked_at from tokens t join tokens m "
                                     "on m.id = t.minted_by where m.id = %s", (minter_id,))
                self.assertTrue(rows and all(ok for (ok,) in rows), rows)
                for status, _, body in late:
                    if status == 201 and minter_id == self.org_id:
                        self.assertEqual(self.call("GET", "/v1/whoami", token=body["token"])[0], 401)
                self.assertEqual(self.mint(secret)[0], 401)

    def test_a_revocation_never_waits_on_a_row_the_caller_may_not_see(self):
        # The revocation's row lock applies whose-token-is-it before it locks: a row held by another session that
        # the caller may not see is not waited for, so the 404 for it is the same answer, at once, as for an id
        # that names no token. Waiting would tell existing ids apart (a slow 503 against a quick 404).
        from test_minting import raw_answer
        _, other_admin = self.make_token(["admin"], "Other operator")
        other_admin_id = self.as_owner("select id from tokens where label = 'Other operator'")[0][0]
        sibling_id, _ = self.make_token(["write:games", "mint:games"], "Sibling", minted_by=self.admin_id)
        nephew_id, _ = self.make_token(["read:games/a"], "Sibling's child", minted_by=sibling_id)
        child_id, _ = self.make_token(["read:games/a"], "Own child", minted_by=self.org_id)
        hidden = {"an admin": other_admin_id, "a sibling": sibling_id, "a sibling's child": nephew_id,
                  "its own minter": self.admin_id, "itself": self.org_id}
        held = self.held()
        held.execute("select 1 from tokens where id = any(%s) for update", (list(hidden.values()),))

        def revoke_raw(token_id: str) -> bytes:
            return raw_answer(self.port, (f"DELETE /v1/tokens/{token_id} HTTP/1.1\r\nHost: localhost\r\n"
                                          f"Authorization: Bearer {self.org}\r\n\r\n").encode())
        nobody = revoke_raw("0123456789abcdef")
        self.assertIn(b" 404 ", nobody[:20])
        for name, token_id in hidden.items():
            with self.subTest(row=name):
                self.assertEqual(revoke_raw(token_id), nobody)
                # Answered while the other session still holds the row, and no request is left waiting on it.
                self.assertEqual(held.info.transaction_status, psycopg.pq.TransactionStatus.INTRANS)
                self.assertEqual(self.lock_waiters(), 0)
        held.rollback()
        self.assertEqual(self.as_owner("select count(*) from tokens where revoked_at is not null"), [(0,)])
        # The guard lets the caller's own token through: a held row of its own child is waited for, then revoked.
        held = self.held()
        held.execute("select 1 from tokens where id = %s for update", (child_id,))
        q = self.in_thread(lambda: self.revoke_call(self.org, child_id))
        self.wait_for_waiters(1)
        held.commit()
        self.assertEqual(self.result(q)[0], 200)

    def test_a_token_minted_first_stops_the_moment_its_mint_minters_revocation_commits(self):
        status, _, minted = self.mint(self.org)
        self.assertEqual(status, 201)
        held = self.held_revocation(self.org_id)
        self.assertEqual(self.call("GET", "/v1/whoami", token=minted["token"])[0], 200)   # not committed yet
        held.commit()
        self.assertEqual(self.call("GET", "/v1/whoami", token=minted["token"])[0], 401)

    def test_a_revocation_waits_for_a_mint_in_progress_and_neither_deadlocks(self):
        # Two mints by tokens of one chain (the admin, and the organiser it minted) are held at their inserts, with
        # their share locks taken; revocations of the top of the chain and of the organiser arrive meanwhile. When
        # the inserts are let go, the mints commit first and the revocations after: no deadlock, no 500.
        _, other_admin = self.make_token(["admin"], "Other operator")
        gate = self.held()
        gate.execute("lock table tokens in share mode")
        by_admin = self.in_thread(lambda: self.mint(self.admin))
        by_org = self.in_thread(lambda: self.mint(self.org))
        self.wait_for_waiters(2)
        revoke_admin = self.in_thread(lambda: self.revoke_call(other_admin, self.admin_id))
        revoke_org = self.in_thread(lambda: self.revoke_call(other_admin, self.org_id))
        self.wait_for_waiters(4)
        gate.commit()
        minted_by_admin, minted_by_org = self.result(by_admin), self.result(by_org)
        self.assertEqual((minted_by_admin[0], minted_by_org[0]), (201, 201))
        self.assertEqual((self.result(revoke_admin)[0], self.result(revoke_org)[0]), (200, 200))
        # The admin's token does not depend on it; the organiser's ends with it (§3).
        self.assertEqual(self.call("GET", "/v1/whoami", token=minted_by_admin[2]["token"])[0], 200)
        self.assertEqual(self.call("GET", "/v1/whoami", token=minted_by_org[2]["token"])[0], 401)
        self.assert_no_transaction_left_open()

    def test_a_minter_that_expires_while_its_mint_waits_is_refused(self):
        # The minter is judged again at the time of the statement that reads it after the lock, not at the start of
        # the mint's transaction: here its expiry passes while the mint waits for the row.
        held = self.held()
        held.execute("update tokens set label = label where id = %s", (self.org_id,))          # holds the row
        q = self.in_thread(lambda: self.mint(self.org))
        self.wait_for_waiters(1)
        held.execute("update tokens set expires_at = clock_timestamp() + interval '200 milliseconds' "
                     "where id = %s", (self.org_id,))
        deadline = time.monotonic() + WAIT
        while not held.execute("select clock_timestamp() > expires_at from tokens where id = %s",
                               (self.org_id,)).fetchone()[0]:
            assert time.monotonic() < deadline
            time.sleep(0.05)
        before = self.count()
        held.commit()
        status, _, body = self.result(q)
        self.assertEqual((status, body["error"]), (401, "unauthorized"))
        self.assertEqual(self.count(), before)

    def test_a_revocation_waiting_on_another_then_answers_with_the_first_time(self):
        member_id, _ = self.make_token(["read:games/a"], minted_by=self.org_id)
        held = self.held_revocation(member_id)
        q = self.in_thread(lambda: self.revoke_call(self.org, member_id))
        self.wait_for_waiters(1)
        held.commit()
        status, _, body = self.result(q)
        (first,) = self.as_owner("select revoked_at from tokens where id = %s", (member_id,))[0]
        self.assertEqual(status, 200)
        self.assertEqual(body["revoked_at"], first.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"))

    def test_mints_and_revocations_racing_for_real(self):
        # Two revocations of one token, two mints at once, and a mint racing the revocation of its minter: never a
        # 500, never a minted token that outlives its minter, and no connection left in a transaction.
        for r in range(10):
            org_id, org = self.make_token(["write:games", "mint:games"], minted_by=self.admin_id)
            member_id, _ = self.make_token(["read:games/a"], minted_by=org_id)
            r1 = self.in_thread(lambda: self.revoke_call(org, member_id))
            r2 = self.in_thread(lambda: self.revoke_call(self.admin, member_id))
            m1 = self.in_thread(lambda: self.mint(org))
            m2 = self.in_thread(lambda: self.mint(org))
            a1, a2 = self.result(r1), self.result(r2)
            self.assertEqual((a1[0], a2[0]), (200, 200))
            self.assertEqual(a1[2]["revoked_at"], a2[2]["revoked_at"])
            b1, b2 = self.result(m1), self.result(m2)
            self.assertEqual((b1[0], b2[0]), (201, 201))
            self.assertNotEqual(b1[2]["id"], b2[2]["id"])
            m3 = self.in_thread(lambda: self.mint(org))
            gone = self.in_thread(lambda: self.revoke_call(self.admin, org_id))
            c = self.result(m3)
            self.assertEqual(self.result(gone)[0], 200)
            self.assertIn(c[0], (201, 401), c)
            if c[0] == 201:
                self.assertEqual(self.call("GET", "/v1/whoami", token=c[2]["token"])[0], 401)
        self.assert_no_transaction_left_open()


def restore_file(*documents: Tuple[str, Any], etags: Any = None) -> dict:
    """A restore file of the documents (path, body), grouped by collection, in the order given."""
    collections: dict = {}
    for path, body in documents:
        d = {"path": path, "body": body}
        if etags and path in etags:
            d["etag"] = etags[path]
        collections.setdefault(path.rpartition("/")[0], []).append(d)
    return {"format": "coffer-backup/1", "collections": [{"path": c, "documents": ds} for c, ds in collections.items()]}


class RestoreRaceTest(RaceTestCase):
    """A restore against concurrent writes (design.md §4, §6, and the concurrency plan in §6): it locks the rows of
    the collections it names FOR SHARE, as a document write does, and numbers each new version from the newest it
    read, so the outcome is always one of the designed ones: it commits whole, or it is undone whole and answers 409
    with the document in conflict. Never two rows with one version, never a half-applied restore, never a 500,
    never a pooled connection left in a transaction."""

    def setUp(self):
        super().setUp()
        self.create("games")
        self.etag = self.created("games/a", {"n": 1})

    def restore(self, body: dict, token: str = None) -> Tuple[int, Any, Any]:
        return self.call("POST", "/v1/restore", token=token or self.admin, body=body)

    def no_transaction_left_open(self) -> None:
        self.assertEqual(self.cluster.sql(self.dbname, "select count(*) from pg_stat_activity where "
                                          f"usename = '{SERVICE}' and state like 'idle in transaction%'"), [(0,)])

    def held_insert(self, path: str, version: int) -> psycopg.Connection:
        other = self.held()
        other.execute("insert into versions (path, version, write_id, body, kind, token_id, writer) values "
                      "(%s, %s, 'abcdef01', '{\"n\": \"other\"}', 'put', %s, 'Other')", (path, version, self.admin_id))
        return other

    def test_a_restore_that_loses_to_a_write_held_open_is_undone_whole_with_409(self):
        # The restore read version 1, names it, and adds version 2 of games/a, a new document and a collection; a
        # put of version 2 is held open. When it commits, the restore's insert fails on the key: nothing of it stays.
        other = self.held_insert("games/a", 2)
        before = self.as_owner("select count(*) from versions")
        q = self.in_thread(lambda: self.restore(restore_file(("games/new", {"x": 1}), ("games/a", {"n": "mine"}),
                                                             ("fresh/b", {}), etags={"games/a": self.etag})))
        self.wait_for_waiters(1)
        other.commit()
        status, _, body = self.result(q)
        self.assertEqual((status, body["error"]), (409, "restore_stopped"), body)
        report = body["report"]
        self.assertEqual([(c["path"], c["current"]["etag"]) for c in report["documents"]["conflicts"]],
                         [("games/a", "2-abcdef01")])
        self.assertEqual(report["documents"]["updated"], [])
        self.assertEqual(self.as_owner("select count(*) from versions"), [(before[0][0] + 1,)])
        self.assertEqual(self.as_owner("select path from collections order by path"), [("games",)])
        self.no_transaction_left_open()

    def test_a_restore_waiting_on_a_write_that_rolls_back_goes_through(self):
        other = self.held_insert("games/a", 2)
        q = self.in_thread(lambda: self.restore(restore_file(("games/a", {"n": "mine"}), etags={"games/a": self.etag})))
        self.wait_for_waiters(1)
        other.rollback()
        status, _, body = self.result(q)
        self.assertEqual((status, body["documents"]["updated"]), (200, ["games/a"]))
        self.assertEqual(self.get("games/a")[2]["body"], {"n": "mine"})

    def test_a_restore_waits_for_a_drop_in_progress_and_then_stops(self):
        drop = self.held()
        drop.execute("update collections set dropped_at = now() where path = 'games'")
        q = self.in_thread(lambda: self.restore(restore_file(("games/a", {"n": 2}), etags={"games/a": self.etag})))
        self.wait_for_waiters(1)
        drop.commit()
        status, _, body = self.result(q)
        self.assertEqual((status, body["report"]["collections"]["dropped"]), (409, ["games"]))
        self.assertEqual(self.as_owner("select count(*) from versions"), [(1,)])

    def test_a_restore_waiting_on_a_drop_that_is_undone_goes_through(self):
        drop = self.held()
        drop.execute("update collections set dropped_at = now() where path = 'games'")
        q = self.in_thread(lambda: self.restore(restore_file(("games/a", {"n": 2}), etags={"games/a": self.etag})))
        self.wait_for_waiters(1)
        drop.rollback()
        self.assertEqual(self.result(q)[0], 200)

    def test_a_drop_waits_for_a_restore_in_progress(self):
        # The restore is held at its insert (a lock on versions); the drop must wait for its share lock on the
        # collection's row, and lands after it.
        gate = self.held()
        gate.execute("lock table versions in share mode")
        restore = self.in_thread(lambda: self.restore(restore_file(("games/a", {"n": 2}), ("games/b", {}),
                                                                   etags={"games/a": self.etag})))
        self.wait_for_waiters(1)
        drop = self.in_thread(lambda: self.call("DELETE", "/v1/collections/games", token=self.admin))
        self.wait_for_waiters(2)
        gate.commit()
        self.assertEqual(self.result(restore)[0], 200)
        self.assertEqual(self.result(drop)[0], 200)
        self.assertEqual(self.as_owner("select bool_and(v.written_at < c.dropped_at) from versions v, collections c "
                                       "where v.version = 2 or v.path = 'games/b'"), [(True,)])

    def test_two_restores_of_the_same_documents_in_opposite_orders_one_wins_and_neither_deadlocks(self):
        # Both read the same versions and are held at their inserts. The files name the documents in opposite
        # orders; the restores insert in path order, so the second waits on the first's first row and never holds
        # a row the first needs. When the first commits, the second fails on the key: 409, nothing of it written.
        self.created("games/b", {"n": 1})
        etags = {"games/a": self.etag, "games/b": self.get("games/b")[2]["etag"]}
        gate = self.held()
        gate.execute("lock table versions in share mode")
        one = self.in_thread(lambda: self.restore(restore_file(("games/a", {"w": 1}), ("games/b", {"w": 1}),
                                                               ("games/c", {"w": 1}), etags=etags)))
        two = self.in_thread(lambda: self.restore(restore_file(("games/c", {"w": 2}), ("games/b", {"w": 2}),
                                                               ("games/a", {"w": 2}), etags=etags)))
        self.wait_for_waiters(2)
        gate.commit()
        answers = sorted([self.result(one), self.result(two)], key=lambda a: a[0])
        self.assertEqual([a[0] for a in answers], [200, 409], answers)
        winner = answers[0][2]
        bodies = {self.get(p)[2]["body"]["w"] for p in ("games/a", "games/b", "games/c")}
        self.assertEqual(len(bodies), 1)                     # all three from one restore, none from the other
        self.assertEqual(self.as_owner("select count(*), count(distinct (path, version)) from versions"), [(5, 5)])
        self.assertEqual(sorted(winner["documents"]["updated"]), ["games/a", "games/b"])
        self.no_transaction_left_open()

    def test_a_restore_creating_a_collection_and_a_creation_of_it_serialise(self):
        # Creation takes the one advisory lock (§4); the restore takes it before it creates, and reads the
        # collections again under it. Whichever is first, the other sees it: a creation after the restore answers
        # 409; a restore after the creation finds the collection there and writes into it.
        for first in ("create", "restore"):
            with self.subTest(first=first):
                path = "first-" + first
                gate = self.held()
                gate.execute("lock table collections in share mode")
                create = lambda: self.call("POST", "/v1/collections", token=self.admin, body={"path": path})
                restore = lambda: self.restore(restore_file((path + "/x", {})))
                q1 = self.in_thread(create if first == "create" else restore)
                self.wait_for_waiters(1)
                q2 = self.in_thread(restore if first == "create" else create)
                self.wait_for_waiters(2)
                gate.commit()
                a1, a2 = self.result(q1), self.result(q2)
                if first == "create":
                    self.assertEqual((a1[0], a2[0]), (201, 200))
                    self.assertEqual((a2[2]["collections"]["created"], a2[2]["documents"]["created"]),
                                     ([], [path + "/x"]))
                else:
                    self.assertEqual((a1[0], a2[0], a2[2]["error"]), (200, 409, "collection_clash"))
                self.assertEqual(self.as_owner("select count(*) from collections where path = %s", (path,)), [(1,)])

    def test_a_restore_creating_a_nested_path_while_its_parent_is_created_is_a_clash(self):
        gate = self.held()
        gate.execute("lock table collections in share mode")
        create = self.in_thread(lambda: self.call("POST", "/v1/collections", token=self.admin, body={"path": "top"}))
        self.wait_for_waiters(1)
        restore = self.in_thread(lambda: self.restore(restore_file(("top/sub/x", {}))))
        self.wait_for_waiters(2)
        gate.commit()
        self.assertEqual(self.result(create)[0], 201)
        status, _, body = self.result(restore)
        self.assertEqual((status, body["report"]["collections"]["clash"]),
                         (409, [{"path": "top/sub", "collection": "top"}]))

    def test_a_collection_inserted_in_sql_meanwhile_undoes_the_restore(self):
        # An admin's insert in SQL takes no advisory lock: the primary key stops the restore's row, and the restore
        # is undone whole and answers 409 naming the clash, not 500.
        other = self.held()
        other.execute("insert into collections (path) values ('sqlmade')")
        q = self.in_thread(lambda: self.restore(restore_file(("sqlmade/x", {}), ("games/b", {}))))
        self.wait_for_waiters(1)
        other.commit()
        status, _, body = self.result(q)
        self.assertEqual((status, body["report"]["collections"]["clash"]),
                         (409, [{"path": "sqlmade", "collection": "sqlmade"}]))
        self.assertEqual(self.as_owner("select count(*) from versions where path = 'games/b'"), [(0,)])
        self.no_transaction_left_open()

    def test_restores_puts_deletes_and_drops_racing_for_real(self):
        # Never a 500, never two rows with one version, and every restore either whole or not at all.
        for r in range(12):
            etag = self.get("games/a")[2]["etag"]
            f = restore_file(("games/a", {"r": r}), ("games/n%d" % r, {"r": r}), etags={"games/a": etag})
            q_restore = self.in_thread(lambda: self.restore(f))
            q_restore2 = self.in_thread(lambda: self.restore(f))
            q_put = self.in_thread(lambda: self.put("games/a", {"put": r}, etag=etag))
            answers = [self.result(q) for q in (q_restore, q_restore2, q_put)]
            for status, _, body in answers[:2]:
                self.assertIn(status, (200, 409), body)
            self.assertIn(answers[2][0], (200, 412))
            created = self.as_owner("select count(*) from versions where path = %s", ("games/n%d" % r,))[0][0]
            self.assertEqual(created, 1 if any(a[0] == 200 for a in answers[:2]) else 0)
            if r % 4 == 3:
                q_drop = self.in_thread(lambda: self.call("DELETE", "/v1/collections/games", token=self.admin))
                q_r = self.in_thread(lambda: self.restore(restore_file(("games/z%d" % r, {}))))
                self.assertEqual(self.result(q_drop)[0], 200)
                self.assertIn(self.result(q_r)[0], (200, 409))
                self.assertEqual(self.call("POST", "/v1/collections/games/undrop", token=self.admin)[0], 200)
        self.assertEqual(self.as_owner("select count(*) = count(distinct (path, version)) from versions"), [(True,)])
        self.no_transaction_left_open()


class RestoreInsertOrderTest(RaceTestCase):
    """§6: a restore inserts its versions in path order, whatever the order of the file, so two restores of the same
    documents never wait on each other's rows in opposite orders (which would deadlock). Read from the database's
    statement log, since whether two racing restores interleave row by row is up to the scheduler."""

    def before_start(self):
        self.cluster.sql("postgres", f"alter database {self.dbname} set log_statement = 'all'")

    def test_the_versions_go_in_in_path_order(self):
        import os
        self.create("games")
        path = os.path.join(self.cluster.dir, "log")
        with open(path, "rb") as f:
            f.seek(0, 2)
            start = f.tell()
        names = ["games/e", "games/a", "games/d", "games/b", "games/c"]
        status, _, body = self.call("POST", "/v1/restore", token=self.admin, body=restore_file(
            *[(n, {"n": n}) for n in names]))
        self.assertEqual(status, 200, body)
        with open(path, "rb") as f:
            f.seek(start)
            lines = f.read().decode("utf-8", "replace").splitlines()
        inserted = [m.group(1) for line in lines
                    for m in [re.search(r"DETAIL:  Parameters: \$1 = '(games/[a-e])'", line)] if m]
        self.assertEqual(inserted, sorted(names))


class TokenLockTimeoutTest(RaceTestCase):
    """A mint waiting on a row held by another session is bound by the statement limit every call of the service has
    (server.STATEMENT_TIMEOUT, set short here): it answers 503 and gives its connection back, outside a
    transaction."""

    def before_start(self):
        from coffer_service import server as server_module
        patcher = mock.patch.object(server_module, "STATEMENT_TIMEOUT", "1s")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_mint_held_past_the_statement_limit_answers_503_and_frees_its_connection(self):
        with self.server.app.pool.connection() as conn:
            self.assertEqual(conn.execute("show statement_timeout").fetchone()[0], "1s")
        held = self.held()
        held.execute("select 1 from tokens where id = %s for update", (self.admin_id,))
        started = time.monotonic()
        status, headers, body = self.call("POST", "/v1/tokens", token=self.admin,
                                          body={"label": "x", "scopes": ["read:games"]})
        self.assertEqual((status, body["error"]), (503, "unavailable"))
        self.assertLess(time.monotonic() - started, 8)        # the 1 s limit, not the default 10 s
        held.rollback()
        self.assertEqual(self.as_owner("select count(*) from tokens"), [(1,)])
        self.assertEqual(self.cluster.sql(self.dbname, "select count(*) from pg_stat_activity where "
                                          f"usename = '{SERVICE}' and state like 'idle in transaction%'"), [(0,)])
        self.assertEqual(self.call("POST", "/v1/tokens", token=self.admin,
                                   body={"label": "x", "scopes": ["read:games"]})[0], 201)


class SynchronousCommitTest(RaceTestCase):
    """§4: "Each write transaction turns synchronous_commit on for itself". The test cluster runs with it off, and
    this test's database logs every statement, so the log shows each write transaction's own setting."""

    def before_start(self):
        self.cluster.sql("postgres", f"alter database {self.dbname} set log_statement = 'all'")

    def log_of(self, action: Callable[[], Any]) -> List[str]:
        import os
        path = os.path.join(self.cluster.dir, "log")
        with open(path, "rb") as f:
            f.seek(0, 2)
            start = f.tell()
        action()
        with open(path, "rb") as f:
            f.seek(start)
            return f.read().decode("utf-8", "replace").splitlines()

    def statements(self, lines: List[str]) -> List[str]:
        out = []
        for line in lines:
            m = re.search(r"LOG:  (?:statement|execute [^:]*): (.*)$", line)
            if m:
                out.append(m.group(1).strip().lower())
        return out

    def test_every_write_transaction_turns_synchronous_commit_on_before_it_writes(self):
        writes = {
            "create": lambda: self.create("games"),
            "put": lambda: self.created("games/a", {}),
            "delete": lambda: self.delete("games/a", self.get("games/a")[2]["etag"]),
            "drop": lambda: self.drop("games"),
            "undrop": lambda: self.call("POST", "/v1/collections/games/undrop", token=self.admin),
            "mint": lambda: self.call("POST", "/v1/tokens", token=self.admin,
                                      body={"label": "x", "scopes": ["read:games"]}),
            "restore": lambda: self.call("POST", "/v1/restore", token=self.admin, body={
                "format": "coffer-backup/1", "collections": [{"path": "notes", "documents": [
                    {"path": "notes/a", "body": {}}]}]}),
            "revoke": lambda: self.call("DELETE", "/v1/tokens/" + self.admin_id, token=self.admin),
        }
        for name, action in writes.items():
            with self.subTest(write=name):
                done = self.statements(self.log_of(action))
                begin = done.index("begin")
                sync = done.index("set local synchronous_commit = on")
                change = next(i for i, s in enumerate(done) if s.startswith(("insert", "update")))
                commit = done.index("commit")
                self.assertTrue(begin < sync < change < commit, done)


if __name__ == "__main__":
    unittest.main()
