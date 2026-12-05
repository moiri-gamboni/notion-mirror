"""The webhook receiver's verification-token handshake against its real HTTP handler.

Notion's subscription handshake POSTs {"verification_token": ...} once, and that token is
then the HMAC key for every event. The receiver is reachable from the internet, so the
handshake must be accepted only while no secret is stored: otherwise anyone who can reach
the URL replaces the key, forges events and locks Notion out.

Fully offline: the handler runs on a loopback port chosen by the OS, state lives in a temp
directory, and ntfy is stubbed into a recorder.
"""
import hashlib
import hmac
import http.client
import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from unittest import mock

# `unittest discover tests` makes tests/ the top-level dir, so the
# modules under test are not importable without this.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import webhook_receiver as wr  # noqa: E402

FIRST = "secret_first_0123456789abcdef"
ATTACKER = "secret_attacker_fedcba9876543210"


class HandshakeTestCase(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        d = self.tmp.name
        for name, path in (("STATE", d),
                           ("TOKEN_FILE", os.path.join(d, "webhook-secret")),
                           ("EVENTS", os.path.join(d, "webhook-events.jsonl")),
                           ("DB_EVENTS", os.path.join(d, "webhook-db-events.json")),
                           ("PROPS_QUEUE", os.path.join(d, "props-probe-queue.json"))):
            p = mock.patch.object(wr, name, path)
            p.start()
            self.addCleanup(p.stop)
        self.notifications = []
        self.logged = []
        for name, rec in (("ntfy", lambda *a, **k: self.notifications.append((a, k))),
                          ("log", self.logged.append)):
            p = mock.patch.object(wr, name, rec)
            p.start()
            self.addCleanup(p.stop)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), wr.Handler)
        self.addCleanup(self.server.server_close)
        t = threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True)
        t.start()
        self.addCleanup(t.join)
        self.addCleanup(self.server.shutdown)

    def post(self, body, signed_with=None):
        """POST raw JSON `body` (bytes, or any JSON value) to the receiver."""
        if not isinstance(body, bytes):
            body = json.dumps(body).encode()
        headers = {"Content-Type": "application/json"}
        if signed_with is not None:
            headers["X-Notion-Signature"] = (
                "sha256=" + hmac.new(signed_with.encode(), body, hashlib.sha256).hexdigest())
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=10)
        try:
            conn.request("POST", wr.PATH_PREFIX, body, headers)
            resp = conn.getresponse()
            return resp.status, resp.read().decode()
        except http.client.RemoteDisconnected:
            # a handler that crashed drops the connection without answering; report
            # that as "no status" so the assertion names it instead of a traceback
            return None, ""
        finally:
            conn.close()

    def handshake(self, token):
        return self.post({"verification_token": token})

    def event(self, signed_with=None):
        return self.post({"type": "page.created", "entity": {"id": "e" * 32}},
                         signed_with=signed_with)

    def store(self, content):
        with open(wr.TOKEN_FILE, "w") as f:
            f.write(content)

    def stored(self):
        with open(wr.TOKEN_FILE) as f:
            return f.read()

    def assert_token_nowhere(self, token, response_body):
        self.assertNotIn(token, response_body)
        self.assertFalse([m for m in self.logged if token in m], "token written to the log")
        self.assertFalse([n for n in self.notifications if token in repr(n)],
                         "token sent in a notification")


class FirstSubscriptionTest(HandshakeTestCase):

    def test_first_token_is_stored_group_readable_and_notified_once(self):
        # group-readable on purpose: under the folder's default ACL the group bits of the
        # creation mode become the mask of the owner's named entry, which is what lets
        # the owner read the token with a plain `cat`
        old_umask = os.umask(0o022)
        self.addCleanup(os.umask, old_umask)

        status, _ = self.handshake(FIRST)

        self.assertEqual(status, 200)
        self.assertEqual(self.stored(), FIRST)
        self.assertEqual(os.stat(wr.TOKEN_FILE).st_mode & 0o777, 0o640)
        self.assertEqual(len(self.notifications), 1)

    def test_the_notification_names_the_file_the_token_is_in(self):
        self.handshake(FIRST)

        message = self.notifications[0][0][1]
        self.assertIn(wr.TOKEN_FILE, message)

    def test_an_empty_or_blank_secret_file_accepts_a_token(self):
        for content in ("", "\n"):
            with self.subTest(content=content):
                self.notifications.clear()
                self.store(content)

                status, _ = self.handshake(FIRST)

                self.assertEqual(status, 200)
                self.assertEqual(self.stored(), FIRST)
                self.assertEqual(len(self.notifications), 1)

    def test_simultaneous_first_tokens_store_exactly_one_whole_secret(self):
        """The other requests arrive while the winner holds its newly created, still empty file.

        Making the winner linger there forces that interleaving instead of hoping the
        scheduler produces it."""
        tokens = [f"secret_racer_{i}_" + "x" * 4000 for i in range(4)]
        real_open = os.open

        def create_then_linger(path, flags, *args):
            fd = real_open(path, flags, *args)
            if path == wr.TOKEN_FILE and flags & os.O_CREAT:
                time.sleep(0.3)
            return fd

        statuses = [None] * len(tokens)

        def go(i):
            statuses[i] = self.handshake(tokens[i])[0]

        threads = [threading.Thread(target=go, args=(i,)) for i in range(len(tokens))]
        with mock.patch.object(os, "open", create_then_linger):
            for t in threads:
                t.start()
            for t in threads:
                t.join()

        self.assertEqual(sorted(statuses), [200] + [409] * (len(tokens) - 1))
        self.assertEqual(self.stored(), tokens[statuses.index(200)])
        self.assertEqual(len(self.notifications), 1)


class StoredSecretTest(HandshakeTestCase):

    def setUp(self):
        super().setUp()
        self.store(FIRST)

    def test_a_second_token_is_refused_and_changes_nothing(self):
        status, body = self.handshake(ATTACKER)

        self.assertEqual(status, 409)
        self.assertEqual(self.stored(), FIRST)
        self.assertEqual(self.notifications, [])
        self.assert_token_nowhere(ATTACKER, body)
        self.assert_token_nowhere(FIRST, body)

    def test_the_refusal_is_logged_with_the_way_to_accept_a_new_subscription(self):
        self.handshake(ATTACKER)

        refusals = [m for m in self.logged if os.path.basename(wr.TOKEN_FILE) in m]
        self.assertEqual(len(refusals), 1, self.logged)
        self.assertIn("already stored", refusals[0])
        self.assertIn("delete", refusals[0])

    def test_events_signed_with_the_stored_secret_still_pass_and_the_attackers_fail(self):
        self.handshake(ATTACKER)

        self.assertEqual(self.event(signed_with=FIRST)[0], 200)
        self.assertEqual(self.event(signed_with=ATTACKER)[0], 401)


class MalformedTokenTest(HandshakeTestCase):
    BAD = (None, 5, 1.5, True, {"a": "b"}, ["x"], "", "   ", "\ud800")

    def test_a_token_that_is_not_a_nonempty_string_is_refused_and_writes_nothing(self):
        for bad in self.BAD:
            with self.subTest(token=bad):
                status, _ = self.handshake(bad)

                self.assertEqual(status, 400)
                self.assertFalse(os.path.exists(wr.TOKEN_FILE))
                self.assertEqual(self.notifications, [])

    def test_a_malformed_token_leaves_a_stored_secret_alone(self):
        self.store(FIRST)
        for bad in self.BAD:
            with self.subTest(token=bad):
                self.assertEqual(self.handshake(bad)[0], 400)
                self.assertEqual(self.stored(), FIRST)


class NonObjectBodyTest(HandshakeTestCase):
    """Valid JSON that is not an object has no token and no event type to read."""
    BODIES = (5, [1], "x", None, "verification_token", ["verification_token"])

    def test_a_body_that_is_not_an_object_is_refused_whether_or_not_a_secret_is_stored(self):
        for stored in (None, FIRST):
            if stored:
                self.store(stored)
            for body in self.BODIES:
                with self.subTest(stored=bool(stored), body=body):
                    self.assertEqual(self.post(body)[0], 400)
                    self.assertEqual(os.path.exists(wr.TOKEN_FILE), bool(stored))
                    self.assertFalse(os.path.exists(wr.EVENTS))
                    self.assertEqual(self.notifications, [])
        self.assertEqual(self.stored(), FIRST)


class RequestLogTest(HandshakeTestCase):
    """What a client sends reaches the log only as one bounded line without control
    characters: the journal starts a new record at a newline or a NUL and after 48K, and a
    reader that goes by how a record starts must never be handed one that starts with a
    client's bytes."""

    def raw(self, request):
        with socket.create_connection(("127.0.0.1", self.server.server_address[1]), timeout=10) as s:
            s.sendall(request)
            s.settimeout(10)
            answer = b""
            try:
                while chunk := s.recv(65536):
                    answer += chunk
            except TimeoutError:
                pass
        return answer

    def test_control_characters_in_a_request_line_are_escaped(self):
        self.raw(b"GET /x\x00[12:00:00] giving up capture for ab12 HTTP/1.1\r\n\r\n")

        self.assertTrue(self.logged)
        for line in self.logged:
            self.assertFalse([c for c in line if ord(c) < 32 or ord(c) == 127], repr(line))
        self.assertTrue([m for m in self.logged if "\\x00[12:00:00]" in m], self.logged)

    def test_a_long_request_line_is_cut(self):
        self.raw(b"GET /" + b"a" * 60000 + b" HTTP/1.1\r\n\r\n")

        self.assertTrue(self.logged)
        self.assertLessEqual(max(len(m) for m in self.logged), wr.LOG_LINE_MAX)

    def test_a_content_length_that_is_no_size_is_refused_without_a_traceback(self):
        for bad in (b"abc", b"-1", b"a" * 50000):
            with self.subTest(bad=bad[:10]):
                answer = self.raw(b"POST " + wr.PATH_PREFIX.encode() + b" HTTP/1.1\r\nContent-Length: "
                                  + bad + b"\r\n\r\n")
                self.assertTrue(answer.startswith(b"HTTP/1.0 400 ") or answer.startswith(b"HTTP/1.1 400 "),
                                answer[:80])


class EventIntakeTest(HandshakeTestCase):

    def test_an_unsigned_event_is_rejected_while_no_secret_is_stored(self):
        self.assertEqual(self.event()[0], 401)
        self.assertFalse(os.path.exists(wr.EVENTS))

    def test_an_empty_or_blank_secret_file_is_no_key_for_events(self):
        for content in ("", " \n"):
            with self.subTest(content=content):
                self.store(content)

                self.assertEqual(self.event(signed_with="")[0], 401)
                self.assertFalse(os.path.exists(wr.EVENTS))

    def test_an_event_signed_with_the_first_token_is_accepted_and_logged(self):
        self.handshake(FIRST)

        self.assertEqual(self.event(signed_with=FIRST)[0], 200)
        with open(wr.EVENTS) as f:
            self.assertEqual(len(f.readlines()), 1)


if __name__ == "__main__":
    unittest.main()
