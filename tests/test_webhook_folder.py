"""The receiver's own folder, `<state>/webhook`.

On a machine where the receiver runs as an account of its own, that account may write
this one folder and nothing else of the mirror, because the owner's jobs open files in
`_meta/state` by fixed names and would follow a link the account planted there. So the
receiver's seven files live in `<state>/webhook` when that directory exists (else in
`<state>` itself, as on a machine that runs the receiver as the owner), the receiver and
the engine choose it by the same test, and the owner's side never follows a link at the
name of one of those files.

Fully offline: the receiver's module is imported in a subprocess where its constants are
read, every other check drives the engine's functions over a temp tree.
"""
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from unittest import mock

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
import backfill_resolved_comments as bf  # noqa: E402
import merge_backfill as mb  # noqa: E402
import migrate_comment_ids as mig  # noqa: E402
import mirror_root  # noqa: E402
import refresh  # noqa: E402
import repair_backfill_attribution as rba  # noqa: E402
import webhook_receiver as wr  # noqa: E402
from test_phase_rows import FakeApi  # noqa: E402

#: The receiver's files: the secret, the event log (its rotated segments are `.1`-`.3`
#: of it), the capture log, the probe queue and the processing file the engine renames it
#: to, the capture offset and the database events.
NAMES = ("webhook-secret", "webhook-events.jsonl", "webhook-comments-capture.jsonl",
         "props-probe-queue.json", "props-probe-queue.processing.json",
         "webhook-capture-offset.json", "webhook-db-events.json")

PAGE = "aa" * 16
CID = "cc" * 16
DISC = "dd" * 16
DB = "bb" * 16


def digest(path):
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def make_mirror(root, with_folder):
    """A directory carrying the mirror fingerprint, with `_meta/state[/webhook]`."""
    os.makedirs(os.path.join(root, "workspace", "_databases"))
    state = os.path.join(root, "_meta", "state")
    os.makedirs(os.path.join(state, "webhook") if with_folder else state)
    return state


class FolderChoice(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def test_the_folder_is_used_when_it_is_a_directory(self):
        state = make_mirror(self.tmp, with_folder=True)
        self.assertEqual(mirror_root.webhook_folder(state), os.path.join(state, "webhook"))

    def test_the_state_folder_itself_is_used_without_it(self):
        state = make_mirror(self.tmp, with_folder=False)
        self.assertEqual(mirror_root.webhook_folder(state), state)

    def test_a_plain_file_named_webhook_is_not_a_folder(self):
        state = make_mirror(self.tmp, with_folder=False)
        open(os.path.join(state, "webhook"), "w").close()
        self.assertEqual(mirror_root.webhook_folder(state), state)

    def test_every_name_of_the_receiver_joins_onto_the_chosen_folder(self):
        state = make_mirror(self.tmp, with_folder=True)
        for name in NAMES:
            self.assertEqual(mirror_root.webhook_file(state, name),
                             os.path.join(state, "webhook", name))

    def test_the_constants_name_the_seven_files(self):
        self.assertEqual({mirror_root.WEBHOOK_SECRET, mirror_root.EVENTS, mirror_root.CAPTURE,
                          mirror_root.PROPS_QUEUE, mirror_root.PROPS_PROCESSING,
                          mirror_root.OFFSET, mirror_root.DB_EVENTS}, set(NAMES))


class ReceiverPaths(unittest.TestCase):
    """The receiver resolves its paths when it is imported, so each case imports it afresh
    in a subprocess whose mirror has, or lacks, the folder."""

    def paths_for(self, with_folder):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        state = make_mirror(tmp, with_folder)
        code = ("import json, sys; sys.path.insert(0, sys.argv[1]); import webhook_receiver as w; "
                "print(json.dumps({k: getattr(w, k) for k in "
                "('TOKEN_FILE', 'EVENTS', 'CAPTURE', 'PROPS_QUEUE', 'OFFSET', 'DB_EVENTS')}))")
        env = dict(os.environ, NOTION_MIRROR=tmp, HOME=tmp)
        out = subprocess.run([sys.executable, "-c", code, REPO], env=env, check=True,
                             capture_output=True, text=True).stdout
        return state, json.loads(out)

    def test_with_the_folder_all_its_files_are_in_it(self):
        state, got = self.paths_for(True)
        self.assertEqual(sorted(os.path.basename(p) for p in got.values()),
                         sorted(set(NAMES) - {"props-probe-queue.processing.json"}))
        for p in got.values():
            self.assertEqual(os.path.dirname(p), os.path.join(state, "webhook"), p)

    def test_without_the_folder_they_are_in_the_state_folder_as_before(self):
        state, got = self.paths_for(False)
        for p in got.values():
            self.assertEqual(os.path.dirname(p), state, p)


class EngineSandbox(unittest.TestCase):
    """The engine over a temp state folder: `refresh.STATE` rebound, the per-run caches
    emptied, and `log` recorded."""

    WITH_FOLDER = True

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.mirror = os.path.join(self.tmp, "mirror")
        self.state = make_mirror(self.mirror, self.WITH_FOLDER)
        self.folder = mirror_root.webhook_folder(self.state)
        self.outside = os.path.join(self.tmp, "outside")
        os.makedirs(self.outside)
        self.logged = []
        for name, value in (("STATE", self.state), ("DBS", os.path.join(self.mirror, "workspace", "_databases")),
                            ("log", self.logged.append), ("_WEBHOOK_CAPTURES", None),
                            ("_CONTENT_EDITS", None)):
            p = mock.patch.object(refresh, name, value)
            p.start()
            self.addCleanup(p.stop)

    def put(self, name, text):
        path = os.path.join(self.folder, name)
        with open(path, "w") as f:
            f.write(text)
        return path

    def plant(self, name, text):
        """A symlink at `name` in the receiver's folder to a file outside it; returns the
        outside file (its content is what must never reach a result)."""
        target = os.path.join(self.outside, name + ".target")
        with open(target, "w") as f:
            f.write(text)
        os.symlink(target, os.path.join(self.folder, name))
        return target

    def assert_named_in_log(self, name):
        path = os.path.join(self.folder, name)
        self.assertTrue(any(path + " " in line for line in self.logged), self.logged)


def capture_line(comment_id=CID):
    return json.dumps({"captured_at": "2026-08-01T00:00:00+00:00", "entity_id": PAGE,
                       "entity_type": "page", "page_id": PAGE, "anchor": "(page-level)",
                       "comments": [{"id": comment_id, "text": "hello", "discussion_id": DISC}]}) + "\n"


def event_line(etype, entity_id):
    return json.dumps({"type": etype, "entity": {"id": entity_id},
                       "timestamp": "2026-08-02T10:00:00.000Z"}) + "\n"


class EngineReadsTheFolder(EngineSandbox):

    def test_the_queue_and_the_processing_file_are_in_it(self):
        self.assertEqual(refresh.props_queue_path(), os.path.join(self.folder, "props-probe-queue.json"))
        self.assertEqual(refresh.props_processing_path(),
                         os.path.join(self.folder, "props-probe-queue.processing.json"))

    def test_captures_are_read_from_it(self):
        self.put("webhook-comments-capture.jsonl", capture_line())
        self.assertEqual(list(refresh.webhook_captures()), [PAGE])

    def test_the_capture_parents_are_read_from_it(self):
        self.put("webhook-comments-capture.jsonl", capture_line())
        self.assertEqual(refresh.capture_parents(), {DISC: PAGE})

    def test_edits_and_deletions_are_read_from_its_event_log_and_segments(self):
        self.put("webhook-events.jsonl", event_line("page.content_updated", PAGE))
        self.put("webhook-events.jsonl.2", event_line("comment.deleted", CID))
        self.assertEqual(list(refresh.content_edits()), [PAGE])
        self.assertEqual(list(refresh.webhook_deletions()), [CID])

    def test_database_events_are_read_from_it_and_leave_no_file_behind(self):
        self.put("webhook-db-events.json", json.dumps({DB: {"type": "database.created"}}))
        discovered = set()
        refresh.consume_db_events({"db404": {}}, {"notes": []}, discovered)
        self.assertEqual(discovered, {"db:" + DB})
        self.assertEqual(os.listdir(self.folder), [])


class EngineWithoutTheFolder(EngineSandbox):
    """A machine that runs the receiver as the owner has no such folder and reads the
    state folder as it always did."""

    WITH_FOLDER = False

    def test_the_files_are_in_the_state_folder(self):
        self.assertEqual(refresh.props_queue_path(), os.path.join(self.state, "props-probe-queue.json"))
        self.put("webhook-comments-capture.jsonl", capture_line())
        self.put("webhook-events.jsonl", event_line("page.content_updated", PAGE))
        self.assertEqual(list(refresh.webhook_captures()), [PAGE])
        self.assertEqual(list(refresh.content_edits()), [PAGE])
        self.assertEqual(self.folder, self.state)


class EngineNeverFollowsALink(EngineSandbox):
    """A link at the name of a receiver file, which the account that owns the folder can
    plant, is read as an absent file, and what it points at is neither read nor changed."""

    def test_the_capture_log(self):
        target = self.plant("webhook-comments-capture.jsonl", capture_line())
        before = digest(target)
        self.assertEqual(refresh.webhook_captures(), {})
        self.assert_named_in_log("webhook-comments-capture.jsonl")
        self.assertEqual(digest(target), before)

    def test_the_capture_log_for_the_resolution_check(self):
        self.plant("webhook-comments-capture.jsonl", capture_line())
        self.assertEqual(refresh.capture_parents(), {})
        self.assert_named_in_log("webhook-comments-capture.jsonl")

    def test_the_event_log_and_each_segment(self):
        self.plant("webhook-events.jsonl", event_line("page.content_updated", PAGE)
                   + event_line("comment.deleted", CID))
        self.plant("webhook-events.jsonl.3", event_line("page.content_updated", "ee" * 16))
        self.assertEqual(refresh.content_edits(), {})
        self.assertEqual(refresh.webhook_deletions(), {})
        self.assert_named_in_log("webhook-events.jsonl")
        self.assert_named_in_log("webhook-events.jsonl.3")

    def test_the_database_events(self):
        target = self.plant("webhook-db-events.json", json.dumps({DB: {"type": "database.created"}}))
        before = digest(target)
        discovered = set()
        refresh.consume_db_events({"db404": {}}, {"notes": []}, discovered)
        self.assertEqual(discovered, set())
        self.assert_named_in_log("webhook-db-events.json")
        self.assertEqual(digest(target), before)

    def drain(self):
        api = FakeApi({})
        report = refresh.new_report("rows")
        refresh.drain_props_probe(api, None, {"queue": [], "comment_rows": {}, "probe_policy": {},
                                              "rows": {}, "not_a_db": {}}, report,
                                  types.SimpleNamespace(dry_run=False), set())
        return api

    def test_the_probe_queue(self):
        target = self.plant("props-probe-queue.json", json.dumps([{"row": PAGE}]))
        before = digest(target)
        self.assertEqual(self.drain().calls, [])
        self.assertEqual(digest(target), before)

    def test_the_processing_file(self):
        target = self.plant("props-probe-queue.processing.json", json.dumps([{"row": PAGE}]))
        before = digest(target)
        self.assertEqual(self.drain().calls, [])
        self.assert_named_in_log("props-probe-queue.processing.json")
        self.assertEqual(digest(target), before)


class OpenNoFollow(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def link_to(self, target):
        path = os.path.join(self.tmp, "name")
        os.symlink(target, path)
        return path

    def test_a_regular_file_reads_and_appends(self):
        path = os.path.join(self.tmp, "f")
        with mirror_root.open_no_follow(path, "a") as f:
            f.write("one\n")
        with mirror_root.open_no_follow(path, "a") as f:
            f.write("two\n")
        with mirror_root.open_no_follow(path) as f:
            self.assertEqual(f.read(), "one\ntwo\n")

    def test_a_link_is_refused_by_name_for_reading(self):
        target = os.path.join(self.tmp, "t")
        open(target, "w").write("secret\n")
        path = self.link_to(target)
        with self.assertRaises(mirror_root.LinkRefused) as cm:
            mirror_root.open_no_follow(path)
        self.assertIn(path, str(cm.exception))

    def test_a_dangling_link_is_refused_for_appending_and_creates_nothing(self):
        target = os.path.join(self.tmp, "never-made")
        path = self.link_to(target)
        with self.assertRaises(mirror_root.LinkRefused):
            mirror_root.open_no_follow(path, "a")
        self.assertFalse(os.path.exists(target))

    def test_an_absent_file_is_still_an_absent_file(self):
        with self.assertRaises(FileNotFoundError):
            mirror_root.open_no_follow(os.path.join(self.tmp, "absent"))

    def test_a_fifo_is_refused_without_waiting_for_a_writer(self):
        # A read-only open of a FIFO blocks until someone opens it for writing, so a job
        # that opened one planted at a receiver name would hang holding the mirror lock.
        path = os.path.join(self.tmp, "name")
        os.mkfifo(path)
        outcome = []

        def attempt():
            try:
                mirror_root.open_no_follow(path).close()
                outcome.append("opened")
            except mirror_root.LinkRefused as exc:
                outcome.append(str(exc))

        t = threading.Thread(target=attempt, daemon=True)
        t.start()
        t.join(5)
        if t.is_alive():
            os.close(os.open(path, os.O_WRONLY))  # release the blocked reader
            self.fail("the open waited for a writer")
        self.assertEqual(outcome, [f"{path} is not a regular file"])

    def test_a_directory_is_refused(self):
        path = os.path.join(self.tmp, "name")
        os.mkdir(path)
        with self.assertRaises(mirror_root.LinkRefused):
            mirror_root.open_no_follow(path)


class ToolsRefuseALink(EngineSandbox):
    """The hand-run tools that read or write the capture log refuse, with a message that
    names it, rather than follow a link there."""

    def patched(self, module, attr, name="webhook-comments-capture.jsonl"):
        path = os.path.join(self.folder, name)
        p = mock.patch.object(module, attr, path)
        p.start()
        self.addCleanup(p.stop)
        return path

    def test_merge_backfill_reads_no_link(self):
        path = self.patched(mb, "CAP")
        self.plant("webhook-comments-capture.jsonl", capture_line())
        with self.assertRaises(SystemExit) as cm:
            mb.load_captures()
        self.assertIn(path, str(cm.exception))

    def test_the_repair_reads_no_link(self):
        path = self.patched(rba, "CAP")
        self.plant("webhook-comments-capture.jsonl", capture_line())
        with self.assertRaises(SystemExit) as cm:
            rba.load_backfill_entries()
        self.assertIn(path, str(cm.exception))

    def test_the_backfill_appends_through_no_link(self):
        path = self.patched(bf, "OUT")
        target = self.plant("webhook-comments-capture.jsonl", "")
        before = digest(target)
        with self.assertRaises(SystemExit) as cm:
            bf.open_capture_log()
        self.assertIn(path, str(cm.exception))
        self.assertEqual(digest(target), before)

    def test_the_backfill_appends_to_a_regular_log(self):
        self.patched(bf, "OUT")
        with bf.open_capture_log() as f:
            f.write("x\n")
        with bf.open_capture_log() as f:
            f.write("y\n")
        with open(bf.OUT) as f:
            self.assertEqual(f.read(), "x\ny\n")

    def test_the_id_migration_reads_neither_log_through_a_link(self):
        for name in ("webhook-comments-capture.jsonl", "webhook-comments-capture.jsonl.pre-repair"):
            with self.subTest(name):
                self.plant(name, capture_line())
                with self.assertRaises(SystemExit) as cm:
                    mig.Sources(self.state)
                self.assertIn(os.path.join(self.folder, name), str(cm.exception))
                os.remove(os.path.join(self.folder, name))


class RepairRewritesThroughAFreshFile(EngineSandbox):

    def setUp(self):
        super().setUp()
        self.cap = self.put("webhook-comments-capture.jsonl", capture_line())
        os.chmod(self.cap, 0o660)
        p = mock.patch.object(rba, "CAP", self.cap)
        p.start()
        self.addCleanup(p.stop)

    def test_the_log_is_replaced_whole_with_the_mode_it_had_and_nothing_else_is_left(self):
        new = [{"captured_at": "backfill", "page_id": PAGE, "comments": []}]
        rba.write_captures(new)
        with open(self.cap) as f:
            self.assertEqual([json.loads(ln) for ln in f], new)
        with open(self.cap + ".pre-repair") as f:
            self.assertEqual(f.read(), capture_line())
        self.assertEqual(stat.S_IMODE(os.stat(self.cap).st_mode), 0o660)
        self.assertEqual(stat.S_IMODE(os.stat(self.cap + ".pre-repair").st_mode), 0o660)
        self.assertEqual(sorted(os.listdir(self.folder)),
                         ["webhook-comments-capture.jsonl",
                          "webhook-comments-capture.jsonl.pre-repair"])

    def test_a_link_at_the_backup_name_is_replaced_and_its_target_left_alone(self):
        target = os.path.join(self.outside, "victim")
        open(target, "w").write("untouched\n")
        os.symlink(target, self.cap + ".pre-repair")
        rba.write_captures([])
        self.assertEqual(open(target).read(), "untouched\n")
        self.assertFalse(os.path.islink(self.cap + ".pre-repair"))
        self.assertEqual(open(self.cap + ".pre-repair").read(), capture_line())

    def test_a_link_at_the_log_is_refused_before_anything_is_written(self):
        os.remove(self.cap)
        target = os.path.join(self.outside, "victim")
        open(target, "w").write("untouched\n")
        os.symlink(target, self.cap)
        with self.assertRaises(SystemExit):
            rba.write_captures([])
        self.assertEqual(open(target).read(), "untouched\n")
        self.assertEqual(os.listdir(self.folder), ["webhook-comments-capture.jsonl"])


class ReceiverFiles(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.token_file = os.path.join(self.tmp.name, "webhook-secret")
        p = mock.patch.object(wr, "TOKEN_FILE", self.token_file)
        p.start()
        self.addCleanup(p.stop)

    def test_the_secret_is_created_group_readable(self):
        """Under the folder's default ACL the creation mode's group bits become the mask
        of the file's named entries, so `0o640` is what lets the owner read the token
        the account stored. The user bits are what a machine without ACLs sees."""
        old = os.umask(0o022)
        self.addCleanup(os.umask, old)
        self.assertTrue(wr.store_verification_token("secret_token_0123456789"))
        self.assertEqual(stat.S_IMODE(os.stat(self.token_file).st_mode), 0o640)

    def test_main_refuses_naming_a_missing_folder(self):
        logged = []
        missing = os.path.join(self.tmp.name, "absent")
        with mock.patch.object(wr, "WEBHOOK", missing), mock.patch.object(wr, "log", logged.append), \
             mock.patch.object(wr, "ThreadingHTTPServer") as server:
            self.assertEqual(wr.main(), 1)
        self.assertTrue(any(missing in line for line in logged), logged)
        server.assert_not_called()


if __name__ == "__main__":
    unittest.main()
