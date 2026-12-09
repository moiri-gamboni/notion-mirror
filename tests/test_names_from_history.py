"""`names_from_history.py` reads a removed user's name back from the mirror's own
git history: the same people cell, in a commit made while Notion still sent the name.

Each test builds a small mirror repository in a temp directory, commits it once
with names and once as Notion sends it after a removal, and runs the tool's
functions on that. Nothing reaches the configured mirror or its lock.
"""
import csv
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from contextlib import redirect_stderr, redirect_stdout

TOOLS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, TOOLS)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import names_from_history as nfh  # noqa: E402
from test_people_cells import fake_id  # noqa: E402

DB = "d" * 32
GONE, ALSO_GONE, NEVER_NAMED = fake_id("1"), fake_id("2"), fake_id("3")
SCHEMA = {"id": DB, "title": "Team", "database": {"properties": {
    "Name": {"type": "title"}, "Owner": {"type": "people"}, "Members": {"type": "people"},
    "Created by": {"type": "created_by"}, "Parent": {"type": "relation"}}}}
HEAD = ["_row_id", "Name", "Owner", "Members", "Created by", "Parent"]


class HistoryCase(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="nm-history-")
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.dbs = os.path.join(self.root, "workspace", "_databases")
        self.state = os.path.join(self.root, "_meta", "state")
        os.makedirs(self.state)
        self.git("init", "-q")
        self.week = 0

    def git(self, *args, date=None):
        env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
                   GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid")
        if date:
            env.update(GIT_AUTHOR_DATE=date, GIT_COMMITTER_DATE=date)
        subprocess.run(["git", "-C", self.root, "-c", "core.hooksPath=/dev/null", *args],
                       check=True, env=env, capture_output=True)

    def commit(self, rows, title="Team"):
        """One refresh: the table as it read that week, committed a week after the last."""
        for old in os.listdir(self.dbs) if os.path.isdir(self.dbs) else []:
            shutil.rmtree(os.path.join(self.dbs, old))
        folder = os.path.join(self.dbs, f"{title} {DB}")
        os.makedirs(folder)
        with open(os.path.join(folder, "_schema.json"), "w") as f:
            json.dump(SCHEMA, f)
        with open(os.path.join(folder, f"{title} {DB}.csv"), "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(HEAD)
            w.writerows(rows)
        self.week += 1
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", f"refresh {self.week}",
                 date=f"2026-0{1 + self.week // 4}-{1 + 7 * (self.week % 4):02d}T03:00:00+00:00")

    def find(self, names=None):
        return nfh.find_names(self.root, self.dbs, names or {})

    def users(self, mapping=None, name="users.json"):
        path = os.path.join(self.state, name)
        if mapping is not None:
            with open(path, "w") as f:
                json.dump(mapping, f)
        with open(path) as f:
            return json.load(f)


class FindNames(HistoryCase):
    def test_a_raw_id_takes_the_name_its_cell_held_before(self):
        self.commit([["r1", "One", "Former Member", "Kept, Other Gone", "Former Member", ""]])
        self.commit([["r1", "One", GONE, f"Kept, {ALSO_GONE}", GONE, ""]])
        found = self.find()
        self.assertEqual(found.names, {GONE: "Former Member", ALSO_GONE: "Other Gone"})
        self.assertEqual(found.cells, {GONE: 2, ALSO_GONE: 1})

    def test_the_newest_commit_that_named_it_wins(self):
        self.commit([["r1", "One", "Maiden Name", "", "", ""]])
        self.commit([["r1", "One", "Married Name", "", "", ""]])
        self.commit([["r1", "One", GONE, "", "", ""]])
        self.assertEqual(self.find().names, {GONE: "Married Name"})

    def test_an_id_history_never_named_is_reported_without_a_name(self):
        self.commit([["r1", "One", NEVER_NAMED, "", "", ""]])
        self.commit([["r1", "One", NEVER_NAMED, "", "", ""]])
        found = self.find()
        self.assertEqual(found.names, {})
        self.assertEqual(found.cells, {NEVER_NAMED: 1})

    def test_a_cell_whose_other_people_changed_is_no_evidence(self):
        """The row was edited, so the positions no longer line up."""
        self.commit([["r1", "One", "", "Kept, Somebody", "", ""],
                     ["r2", "Two", "", "A, B, C", "", ""]])
        self.commit([["r1", "One", "", f"Replaced, {GONE}", "", ""],
                     ["r2", "Two", "", f"A, {ALSO_GONE}", "", ""]])
        self.assertEqual(self.find().names, {})

    def test_an_id_under_a_column_that_holds_no_people_is_ignored(self):
        self.commit([["r1", "One", "", "", "", "Some Page"]])
        self.commit([["r1", GONE, "", "", "", GONE]])
        found = self.find()
        self.assertEqual((found.names, found.cells), ({}, {}))

    def test_an_id_the_directory_already_names_is_left_alone(self):
        """The cell on disk predates the name: the next refresh renders it."""
        self.commit([["r1", "One", "Former Member", "", "", ""]])
        self.commit([["r1", "One", GONE, "", "", ""]])
        found = self.find({GONE: "Already Known"})
        self.assertEqual((found.names, found.cells), ({}, {}))

    def test_an_id_the_directory_maps_to_itself_has_no_name_yet(self):
        self.commit([["r1", "One", "Former Member", "", "", ""]])
        self.commit([["r1", "One", GONE, "", "", ""]])
        self.assertEqual(self.find({GONE: GONE}).names, {GONE: "Former Member"})

    def test_a_renamed_database_is_followed_by_its_id(self):
        self.commit([["r1", "One", "Former Member", "", "", ""]], title="Old Title")
        self.commit([["r1", "One", GONE, "", "", ""]], title="Team")
        self.assertEqual(self.find().names, {GONE: "Former Member"})

    def test_two_names_for_one_id_are_both_reported(self):
        self.commit([["r1", "One", "Maiden Name", "", "", ""],
                     ["r2", "Two", "Maiden Name", "", "", ""]])
        self.commit([["r1", "One", "Married Name", "", "", ""],
                     ["r2", "Two", GONE, "", "", ""]])
        self.commit([["r1", "One", GONE, "", "", ""], ["r2", "Two", GONE, "", "", ""]])
        found = self.find()
        self.assertEqual(found.names, {GONE: "Married Name"})
        self.assertEqual(found.other_names, {GONE: ["Maiden Name"]})


class Main(HistoryCase):
    def setUp(self):
        super().setUp()
        self.commit([["r1", "One", "Former Member", "", "", ""]])
        self.commit([["r1", "One", GONE, NEVER_NAMED, "", ""]])
        self.users({"kept": "Kept", GONE: GONE})
        os.environ["NOTION_MIRROR_LOCK"] = os.path.join(self.root, "mirror.lock")
        self.addCleanup(os.environ.pop, "NOTION_MIRROR_LOCK", None)

    def run_main(self, *argv):
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            code = nfh.main(list(argv), root=self.root)
        return code, out.getvalue()

    def seen(self, mapping=None):
        if mapping is None and not os.path.exists(os.path.join(self.state, "names-seen.json")):
            return None
        return self.users(mapping, "names-seen.json")

    def test_without_apply_it_reports_and_writes_nothing(self):
        code, out = self.run_main()
        self.assertEqual(code, 0)
        self.assertIn(f"{GONE}  Former Member", out)
        self.assertIn(NEVER_NAMED, out)
        self.assertEqual(self.users(), {"kept": "Kept", GONE: GONE})
        self.assertIsNone(self.seen())

    def test_apply_records_the_names_among_the_names_seen(self):
        self.seen({"other": "Seen Before"})
        code, _out = self.run_main("--apply")
        self.assertEqual(code, 0)
        self.assertEqual(self.seen(), {"other": "Seen Before", GONE: "Former Member"})
        self.assertEqual(self.users(), {"kept": "Kept", GONE: GONE}, "the map is not written")

    def test_an_id_with_a_name_seen_is_not_searched_for(self):
        self.seen({GONE: "Name Seen"})
        code, out = self.run_main("--apply")
        self.assertEqual(code, 0)
        self.assertNotIn("Former Member", out)
        self.assertEqual(self.seen(), {GONE: "Name Seen"})

    def test_apply_keeps_a_name_a_refresh_recorded_while_it_read_the_history(self):
        def refresh_ends():
            self.seen({GONE: "Name Seen Since"})
        with mock.patch.object(nfh.refresh, "take_lock", refresh_ends):
            code, _out = self.run_main("--apply")
        self.assertEqual(code, 0)
        self.assertEqual(self.seen(), {GONE: "Name Seen Since"})

    def test_apply_refuses_while_another_writer_holds_the_mirror(self):
        import fcntl
        with open(os.environ["NOTION_MIRROR_LOCK"], "w") as holder:
            fcntl.flock(holder.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            code, _out = self.run_main("--apply")
        self.assertEqual(code, 3)
        self.assertIsNone(self.seen())


if __name__ == "__main__":
    unittest.main()
