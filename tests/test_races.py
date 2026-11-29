"""Concurrency (design.md §4): the version check and its race, the locks between document writes and drops, and the
advisory lock between collection creations. Each race is run for real against the database, and where a transaction
can be held open from the test, also in a fixed order."""
import queue
import re
import threading
import time
import unittest
from typing import Any, Callable, List, Tuple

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
