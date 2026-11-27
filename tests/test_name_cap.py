"""Every file or directory name built from a Notion title fits one path component.

A component is at most 255 bytes of UTF-8 on the filesystems the mirror lives on, and
`sanitize` caps a title in characters, so 110 CJK characters (330 bytes) crashed the
nightly with ENAMETOOLONG on the row's own write. The contract these tests pin:

* a name whose final component already fits comes out exactly as the character cap alone
  would have made it — the mirror holds thousands of files matched by name, and a cap
  that renamed valid ones would churn them;
* one that does not fit loses the tail of its title, on a code-point boundary, never the
  id suffix the engine finds the file by.

Titles are synthetic. Fully offline.
"""
import io
import os
import shutil
import sys
import tempfile
import types
import unittest
import urllib.parse
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import refresh  # noqa: E402
from fake_notion import FakeNotion, MirrorSandbox, page_obj, paragraph  # noqa: E402
from test_phase_rows import FakeApi, MirrorTestCase, page  # noqa: E402

NAME_MAX = 255
ID = "ab" * 16
OLD, NEW = "2026-09-01T00:00:00.000Z", "2026-09-24T00:00:00.000Z"

# One distinct run of characters per UTF-8 width, so a cut shows up as a changed prefix.
ALPHABETS = {
    1: "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ",
    2: "".join(chr(0xC0 + i) for i in range(64)),
    3: "".join(chr(0x4E00 + i) for i in range(64)),
    4: "".join(chr(0x1F600 + i) for i in range(64)),
}


def synth(width, n):
    """n characters of `width` bytes each."""
    a = ALPHABETS[width]
    title = "".join(a[i % len(a)] for i in range(n))
    assert len(title.encode()) == n * width
    return title


def nbytes(s):
    return len(s.encode())


def md_files(dirpath):
    return sorted(f for f in os.listdir(dirpath) if f.endswith(".md") and not f.startswith("_schema"))


class MirrorNameTest(unittest.TestCase):
    EXTS = (".md", ".csv", "")  # a row or page file, a database's csv, a database directory

    def test_a_name_that_fits_is_what_the_character_cap_alone_made(self):
        for width in ALPHABETS:
            for ext in self.EXTS:
                for n in range(1, 151):
                    title = synth(width, n)
                    before = f"{refresh.sanitize(title)} {ID}{ext}"
                    if nbytes(before) <= NAME_MAX:
                        self.assertEqual(refresh.mirror_name(title, ID, ext), before,
                                         f"{width}-byte x {n}, {ext!r}")

    def test_a_name_that_does_not_fit_keeps_the_longest_title_prefix_that_does(self):
        cut = 0
        for width in ALPHABETS:
            for ext in self.EXTS:
                for n in range(1, 151):
                    title = synth(width, n)
                    capped, tail = refresh.sanitize(title), f" {ID}{ext}"
                    if nbytes(capped + tail) <= NAME_MAX:
                        continue
                    cut += 1
                    name = refresh.mirror_name(title, ID, ext)
                    self.assertLessEqual(nbytes(name), NAME_MAX)
                    self.assertTrue(name.endswith(tail))
                    head = name[:-len(tail)]
                    self.assertTrue(capped.startswith(head))
                    self.assertGreater(nbytes(head + capped[len(head)] + tail), NAME_MAX,
                                       f"{width}-byte x {n}, {ext!r}: a longer prefix fits")
        self.assertGreater(cut, 0)

    def test_the_longest_title_that_fits_at_each_width(self):
        # (width, ext, characters that fit), worked out from the budget: 255 minus
        # " <32 hex>" plus the extension, i.e. 219 bytes for .md, 218 for .csv, 222 for none.
        # The 3-byte .csv and 4-byte rows leave spare bytes the next character cannot use.
        cases = [(2, ".md", 109), (3, ".md", 73), (4, ".md", 54),
                 (2, ".csv", 109), (3, ".csv", 72), (4, ".csv", 54),
                 (2, "", 111), (3, "", 74), (4, "", 55)]
        for width, ext, fit in cases:
            with self.subTest(width=width, ext=ext):
                self.assertEqual(refresh.mirror_name(synth(width, fit), ID, ext),
                                 f"{synth(width, fit)} {ID}{ext}")
                self.assertEqual(refresh.mirror_name(synth(width, fit + 1), ID, ext),
                                 f"{synth(width, fit)} {ID}{ext}")

    def test_ascii_is_held_by_the_character_cap_before_the_byte_cap_matters(self):
        self.assertEqual(refresh.mirror_name("a" * 400, ID, ".md"), f"{'a' * 150} {ID}.md")

    def test_a_cut_that_lands_after_a_space_leaves_no_trailing_space(self):
        # 72 three-byte characters and a space fill 217 of the 219 bytes; the next one does not fit
        title = synth(3, 72) + " " + synth(3, 10)
        self.assertEqual(refresh.mirror_name(title, ID, ".md"), f"{synth(3, 72)} {ID}.md")

    def test_an_untitled_row_keeps_its_name(self):
        for title in (None, "", " . "):
            self.assertEqual(refresh.mirror_name(title, ID, ".md"), f"untitled {ID}.md")

    def test_names_that_fit_keep_the_spelling_the_mirror_already_holds(self):
        # literals, so the check outlives any edit to `sanitize` itself: a path
        # separator or colon becomes a space, surrounding dots and spaces go
        for title, shown in (("a/b: c.", "a b  c"), ("..hidden..", "hidden"),
                             ("  padded  ", "padded"), ("tab\there", "tab here"),
                             ("日本語 メモ", "日本語 メモ")):
            self.assertEqual(refresh.mirror_name(title, ID, ".md"), f"{shown} {ID}.md")


class AttachmentNameTest(unittest.TestCase):
    URL = "https://files.example.org/a/{}"
    PREF = "abcdef12-1_"

    def setUp(self):
        self._tmp = tempfile.mkdtemp(prefix="nm-attach-")
        self.addCleanup(shutil.rmtree, self._tmp, ignore_errors=True)

    def run_download(self, base, urlopen=None):
        self.dest = os.path.join(self._tmp, "dest")
        walker = types.SimpleNamespace(
            attachments=[(ID, "file", self.URL.format(urllib.parse.quote(base)), "")])
        self.report = refresh.new_report("daily")
        opener = urlopen or (lambda req, timeout=None: _Body(b"payload"))
        with mock.patch.object(refresh.urllib.request, "urlopen", opener):
            return refresh.download_attachments(
                walker, [f"![x](ATTACH:{ID})"], self.dest, lambda bid, i: self.PREF, self.report)

    def test_a_downloaded_file_is_written_with_a_name_that_fits(self):
        # 80 four-byte characters are 320 bytes; 80 three-byte ones, with the prefix, are
        # 251 — a legal name whose temporary `.part` sibling is not
        for width in (3, 4):
            with self.subTest(width=width):
                self.run_download(synth(width, 80) + ".pdf")
                self.assertEqual(self.report["attachments"]["failed"], [])
                (name,) = os.listdir(self.dest)
                self.assertLessEqual(nbytes(name), NAME_MAX)
                self.assertTrue(name.startswith(self.PREF))
                with open(os.path.join(self.dest, name), "rb") as f:
                    self.assertEqual(f.read(), b"payload")
                shutil.rmtree(self.dest)

    def test_a_name_that_fits_is_unchanged(self):
        self.run_download(synth(3, 80) + ".pdf")
        self.assertEqual(os.listdir(self.dest), [self.PREF + synth(3, 80)])

    def test_the_file_is_found_again_by_its_prefix_on_the_next_run(self):
        self.run_download(synth(4, 80) + ".pdf")
        (name,) = os.listdir(self.dest)

        def no_download(req, timeout=None):
            raise AssertionError("downloaded again")
        lines = self.run_download(synth(4, 80) + ".pdf", urlopen=no_download)
        self.assertEqual(os.listdir(self.dest), [name])
        self.assertEqual(self.report["attachments"]["downloaded"], [])
        self.assertEqual(len(lines), 1)


class _Body:
    def __init__(self, data):
        self.buf = io.BytesIO(data)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self, n):
        return self.buf.read(n)


class RowFileTest(MirrorTestCase):
    """The crash site: the hourly props drain re-rendering a row whose title is long CJK."""

    RID = "a" * 32
    OTHER = "b" * 32
    LONG = synth(3, 110)

    def setUp(self):
        super().setUp()
        self.seed_row(self.RID, "Row One")
        self.write_csv([[self.RID, "Row One", "old"]])

    def drain(self, *pages):
        api = FakeApi({p["id"]: p for p in pages})
        refresh.jsave(refresh.props_queue_path(),
                      [{"kind": "props_probe", "row": p["id"]} for p in pages])
        refresh.drain_props_probe(api, None, self.state_dict, self.report, self.args, set())

    def row(self, title, rid=None):
        return page(rid or self.RID, self.DB_ID, title, Status="new")

    def test_a_row_with_a_110_character_cjk_title_is_written(self):
        self.drain(self.row(self.LONG))
        (name,) = md_files(self.dirpath)
        self.assertLessEqual(nbytes(name), NAME_MAX)
        self.assertTrue(name.endswith(f" {self.RID}.md"))
        with open(os.path.join(self.dirpath, name)) as f:
            self.assertIn("| Status | new |", f.read())
        self.assertEqual(self.report["props_probe"]["errors"], [])

    def test_the_next_run_finds_the_truncated_file_instead_of_making_another(self):
        self.drain(self.row(self.LONG))
        (name,) = md_files(self.dirpath)
        path = os.path.join(self.dirpath, name)
        before = os.stat(path).st_mtime_ns
        self.drain(self.row(self.LONG))
        self.assertEqual(md_files(self.dirpath), [name])
        self.assertEqual(os.stat(path).st_mtime_ns, before, "an unchanged row was rewritten")
        self.assertEqual(refresh.index_row_mds(self.dirpath), {self.RID: name})

    def test_a_retitle_that_changes_the_kept_prefix_replaces_the_file(self):
        self.drain(self.row(self.LONG))
        (first,) = md_files(self.dirpath)
        self.drain(self.row(synth(3, 5) + "x" + self.LONG))
        (second,) = md_files(self.dirpath)
        self.assertNotEqual(first, second)
        self.assertLessEqual(nbytes(second), NAME_MAX)

    def test_a_retitle_beyond_the_kept_prefix_keeps_the_same_file(self):
        self.drain(self.row(self.LONG))
        (first,) = md_files(self.dirpath)
        self.drain(self.row(self.LONG + " edited"))
        self.assertEqual(md_files(self.dirpath), [first])

    def test_rows_with_the_same_long_title_stay_two_files_through_their_ids(self):
        self.drain(self.row(self.LONG), self.row(self.LONG, self.OTHER))
        names = md_files(self.dirpath)
        self.assertEqual(len(names), 2)
        self.assertEqual({refresh.ID32.search(n).group(1) for n in names}, {self.RID, self.OTHER})


class PageFileTest(MirrorSandbox):
    PID = "11" * 16
    LONG = synth(3, 110)

    def setUp(self):
        super().setUp()
        self.args = types.SimpleNamespace(dry_run=False)
        self.report = refresh.new_report("daily")

    def run_content(self, api):
        refresh.phase_content(api, self.users, self.state(), self.report, self.args, "daily", set())

    def names(self):
        return [f for f in os.listdir(self.ws) if f.endswith(".md") and refresh.ID32.search(f)]

    def test_a_new_page_with_a_long_title_is_captured_and_found_again(self):
        api = FakeNotion(search=[page_obj(self.PID, self.LONG, le=NEW)],
                         children={self.PID: [paragraph("22" * 16, "text")]})
        self.run_content(api)
        (name,) = self.names()
        self.assertLessEqual(nbytes(name), NAME_MAX)
        self.assertEqual(refresh.index_workspace_pages()[self.PID], os.path.join(self.ws, name))
        # a changed body on the next night rewrites that file rather than adding another
        api = FakeNotion(search=[page_obj(self.PID, self.LONG, le="2026-09-25T00:00:00.000Z")],
                         children={self.PID: [paragraph("22" * 16, "edited")]})
        self.run_content(api)
        self.assertEqual(self.names(), [name])
        self.assertIn("edited", self.read(os.path.join(self.ws, name)))

    def test_a_walked_page_retitled_long_is_renamed_with_its_folder(self):
        old = self.write_page("", self.PID, "Short")
        os.makedirs(old[:-3])
        self.write_meta(page_obj(self.PID, "Short", le=OLD))
        api = FakeNotion(search=[page_obj(self.PID, self.LONG, le=NEW)],
                         children={self.PID: [paragraph("22" * 16, "text")]})
        self.run_content(api)
        (name,) = self.names()
        self.assertLessEqual(nbytes(name), NAME_MAX)
        self.assertTrue(os.path.isdir(os.path.join(self.ws, name[:-3])))
        self.assertFalse(os.path.exists(old[:-3]))

    def test_a_page_retitled_long_without_an_edit_is_renamed_with_its_folder(self):
        old = self.write_page("", self.PID, "Short")
        os.makedirs(old[:-3])
        self.write_meta(page_obj(self.PID, "Short", le=OLD))
        api = FakeNotion(search=[page_obj(self.PID, self.LONG, le=OLD)])
        self.run_content(api)
        (name,) = self.names()
        self.assertLessEqual(nbytes(name), NAME_MAX)
        self.assertTrue(os.path.isdir(os.path.join(self.ws, name[:-3])))
        self.assertFalse(os.path.exists(old[:-3]))


class DatabaseNameTest(MirrorSandbox):
    DB_ID = "5e" * 16
    LONG = synth(3, 110)

    def setUp(self):
        super().setUp()
        self.args = types.SimpleNamespace(dry_run=False)
        self.report = refresh.new_report("daily")
        self.state_dict = self.state()

    def api(self, title):
        db = {"object": "database", "id": refresh.dashed(self.DB_ID),
              "title": [{"plain_text": title}],
              "properties": {"Name": {"id": "title", "name": "Name", "type": "title", "title": {}}}}
        return FakeNotion(dbs={self.DB_ID: (db, [])})

    def test_a_new_database_with_a_long_title_gets_a_directory_and_csv_that_fit(self):
        refresh.capture_new_db(self.api(self.LONG), self.users, self.DB_ID, self.state_dict,
                               self.report, self.args)
        (dirname,) = refresh.db_dirs().values()
        self.assertLessEqual(nbytes(dirname), NAME_MAX)
        csvs = [f for f in os.listdir(os.path.join(self.dbs, dirname)) if f.endswith(".csv")]
        self.assertEqual(len(csvs), 1)
        self.assertLessEqual(nbytes(csvs[0]), NAME_MAX)

    def test_a_database_renamed_to_a_long_title_moves_its_directory_and_csv(self):
        old_dir = os.path.join(self.dbs, f"Short {self.DB_ID}")
        os.makedirs(old_dir)
        refresh.jsave(os.path.join(old_dir, "_schema.json"), {"id": self.DB_ID, "title": "Short"})
        with open(os.path.join(old_dir, f"Short {self.DB_ID}.csv"), "w") as f:
            f.write("_row_id,Name\n")
        refresh.phase_schema_sweep(self.api(self.LONG), self.users, self.state_dict, self.report,
                                   self.args)
        (dirname,) = refresh.db_dirs().values()
        self.assertLessEqual(nbytes(dirname), NAME_MAX)
        csvs = [f for f in os.listdir(os.path.join(self.dbs, dirname)) if f.endswith(".csv")]
        self.assertEqual(len(csvs), 1)
        self.assertLessEqual(nbytes(csvs[0]), NAME_MAX)


if __name__ == "__main__":
    unittest.main()
