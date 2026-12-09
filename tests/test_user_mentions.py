"""An @-mention of a person removed from the workspace keeps their name, and every
name a payload embeds is kept for the day its owner is removed.

Notion sends a mention of a removed user as the id alone, with the text
`@Anonymous`. The user directory (`users.json`) holds the name seen while the
payloads still carried it, so the renderers spell the mention `@<that name>`. As for
a people cell, it is a map read, never a lookup. The directory is fed from the same
payloads: a person or a mention that arrives named is recorded there.

Payload shapes follow live page and block reads of 2026-12-09, ids and names invented.
"""
import json
import os
import shutil
import sys
import tempfile
import types
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import refresh  # noqa: E402
from notion_core.flatten import cell  # noqa: E402
from notion_core.richtext import plain, rich_md  # noqa: E402
from notion_core.walker import Walker  # noqa: E402
from test_people_cells import GONE, MEMBER, UNKNOWN, Directory, bare, people  # noqa: E402

PLAIN = {"bold": False, "italic": False, "strikethrough": False, "underline": False,
         "code": False, "color": "default"}


def text(s):
    return {"type": "text", "text": {"content": s, "link": None}, "annotations": dict(PLAIN),
            "plain_text": s, "href": None}


def mention(uid, name=None):
    """A user mention as the API returns it: named for a member, the id alone and
    `@Anonymous` for a user removed from the workspace."""
    user = {"object": "user", "id": uid}
    if name:
        user.update(name=name, type="person")
    return {"type": "mention", "mention": {"type": "user", "user": user},
            "annotations": dict(PLAIN), "plain_text": f"@{name}" if name else "@Anonymous",
            "href": None}


def directory(seen=None):
    """The engine's user directory: the map of `users.json`, and the names seen in
    payloads (`names-seen.json`), which the renderers feed."""
    users = Directory({GONE: "Former Member", MEMBER: "Old Name"})
    users.seen = dict(seen or {})
    return users


class MentionsOfRemovedUsers(unittest.TestCase):
    def test_a_nameless_mention_reads_the_name_the_directory_keeps(self):
        rts = [text("ask "), mention(GONE), text(" first")]
        self.assertEqual(plain(rts, directory()), "ask @Former Member first")
        self.assertEqual(rich_md(rts, directory()), "ask @Former Member first")

    def test_an_id_the_directory_does_not_know_stays_as_notion_sent_it(self):
        self.assertEqual(plain([mention(UNKNOWN)], directory()), "@Anonymous")
        self.assertEqual(rich_md([mention(UNKNOWN)], directory()), "@Anonymous")

    def test_an_id_the_directory_holds_without_a_name_stays_as_notion_sent_it(self):
        """A failed lookup is cached as the id mapped to itself: not a name."""
        users = Directory({GONE: GONE})
        self.assertEqual(plain([mention(GONE)], users), "@Anonymous")
        self.assertEqual(cell(people(bare(GONE)), users), GONE)

    def test_a_named_mention_keeps_its_own_text(self):
        self.assertEqual(rich_md([mention(MEMBER, "New Name")], directory()), "@New Name")

    def test_without_a_directory_the_text_is_notions(self):
        for users in (None, types.SimpleNamespace(name=lambda ref: "Someone")):
            self.assertEqual(plain([mention(GONE)], users), "@Anonymous")
            self.assertEqual(rich_md([mention(GONE)], users), "@Anonymous")
        self.assertEqual(plain([mention(GONE)]), "@Anonymous")
        self.assertEqual(rich_md([mention(GONE)]), "@Anonymous")

    def test_the_kept_name_is_escaped_and_styled_like_any_text(self):
        item, same = mention(GONE), text("@A*b [c]")
        item["annotations"]["bold"] = same["annotations"]["bold"] = True
        rendered = rich_md([item], Directory({GONE: "A*b [c]"}))
        self.assertEqual(rendered, rich_md([same]))
        self.assertEqual(rendered, r"**@A\*b [c]**")

    def test_the_payload_is_left_as_it_arrived(self):
        item = mention(GONE)
        plain([item], directory())
        rich_md([item], directory())
        self.assertEqual(item, mention(GONE))

    def test_page_and_date_mentions_are_not_touched(self):
        page = {"type": "mention", "mention": {"type": "page", "page": {"id": GONE}},
                "annotations": dict(PLAIN), "plain_text": "Untitled", "href": None}
        self.assertEqual(plain([page], directory()), "Untitled")


class NamesAreKept(unittest.TestCase):
    """A name a payload embeds goes to the names seen, never to the map: the map is
    also what turns a typed name back into an id for a write to Notion, where every
    account added under a name a member also carries makes that name ambiguous."""

    def test_a_named_person_in_a_cell_is_recorded(self):
        users = directory()
        cell(people({"object": "user", "id": MEMBER, "name": "New Name"},
                    {"object": "user", "id": UNKNOWN, "name": "First Seen"}), users)
        self.assertEqual(users.seen, {MEMBER: "New Name", UNKNOWN: "First Seen"})

    def test_created_by_is_recorded(self):
        users = directory()
        cell({"type": "created_by",
              "created_by": {"object": "user", "id": UNKNOWN, "name": "First Seen"}}, users)
        self.assertEqual(users.seen, {UNKNOWN: "First Seen"})

    def test_a_named_mention_is_recorded(self):
        users = directory()
        rich_md([mention(UNKNOWN, "First Seen")], users)
        plain([mention(MEMBER, "New Name")], users)
        self.assertEqual(users.seen, {UNKNOWN: "First Seen", MEMBER: "New Name"})

    def test_a_nameless_reference_records_nothing(self):
        users = directory()
        cell(people(bare(UNKNOWN)), users)
        plain([mention(UNKNOWN)], users)
        self.assertEqual(users.seen, {})

    def test_the_map_is_left_as_it_was(self):
        users = directory()
        cell(people({"object": "user", "id": MEMBER, "name": "New Name"},
                    {"object": "user", "id": UNKNOWN, "name": "First Seen"}), users)
        rich_md([mention(UNKNOWN, "First Seen")], users)
        self.assertEqual(users.map, {GONE: "Former Member", MEMBER: "Old Name"})

    def test_a_directory_that_keeps_no_names_seen_records_nothing(self):
        users = Directory({GONE: "Former Member"})
        cell(people({"object": "user", "id": UNKNOWN, "name": "First Seen"}), users)
        plain([mention(MEMBER, "New Name")], users)
        self.assertEqual(vars(users), {"map": {GONE: "Former Member"}})

    def test_a_nameless_reference_reads_the_names_seen(self):
        users = directory(seen={UNKNOWN: "First Seen"})
        self.assertEqual(cell(people(bare(UNKNOWN)), users), "First Seen")
        self.assertEqual(plain([mention(UNKNOWN)], users), "@First Seen")

    def test_a_name_seen_is_newer_than_the_maps(self):
        users = directory(seen={MEMBER: "New Name"})
        self.assertEqual(cell(people(bare(MEMBER)), users), "New Name")

    def test_the_names_seen_are_saved_in_a_file_of_their_own(self):
        state = tempfile.mkdtemp(prefix="nm-users-")
        self.addCleanup(shutil.rmtree, state, ignore_errors=True)
        with open(os.path.join(state, "users.json"), "w") as f:
            json.dump({MEMBER: "Old Name"}, f)
        with mock.patch.object(refresh, "STATE", state):
            users = refresh.Users(api=None)
            cell(people({"object": "user", "id": UNKNOWN, "name": "First Seen"}), users)
            users.save()
            again = refresh.Users(api=None)
        with open(os.path.join(state, "users.json")) as f:
            self.assertEqual(json.load(f), {MEMBER: "Old Name"})
        self.assertEqual(again.seen, {UNKNOWN: "First Seen"})
        self.assertEqual(cell(people(bare(UNKNOWN)), again), "First Seen")


class WhereMentionsRender(unittest.TestCase):
    """Each place the mirror writes rich text passes the directory on."""

    def test_title_and_rich_text_cells(self):
        for t in ("title", "rich_text"):
            self.assertEqual(cell({"type": t, t: [text("with "), mention(GONE)]}, directory()),
                             "with @Former Member", t)

    def test_a_row_title_and_a_page_title(self):
        page = {"id": GONE, "properties": {"Name": {"type": "title", "title": [mention(GONE)]}}}
        self.assertEqual(refresh.row_title(page, directory()), "@Former Member")
        users = types.SimpleNamespace(map=directory().map, name=lambda ref: "Someone")
        self.assertEqual(refresh.meta_of(dict(page, parent={}), users)["title"], "@Former Member")

    def test_a_block_is_named_and_its_comment_anchor_is_not(self):
        block = {"id": "c5" * 16, "type": "paragraph",
                 "paragraph": {"rich_text": [text("ask "), mention(GONE)]}}
        w = Walker(types.SimpleNamespace(n=0), directory())
        lines = []
        w.render(block, lines, 0)
        self.assertEqual(lines, ["ask @Former Member"])
        # The anchor is the block's text as Notion sent it: the webhook receiver
        # writes the same anchor without a directory, and a comment whose two
        # anchors differ is rewritten at every fold.
        self.assertEqual(w.block_anchors, [("c5" * 16, "ask @Anonymous")])

    def test_a_table_cell_a_caption_and_a_code_block(self):
        api = types.SimpleNamespace(n=0, paginate=lambda *a, **kw: iter([
            {"id": "c7" * 16, "type": "table_row", "table_row": {"cells": [[mention(GONE)]]}}]))
        w = Walker(api, directory())
        lines = []
        w.render({"id": "c6" * 16, "type": "table", "has_children": True,
                  "table": {"table_width": 1, "has_column_header": False}}, lines, 0)
        w.render({"id": "c8" * 16, "type": "code",
                  "code": {"rich_text": [mention(GONE)], "language": "plain text",
                           "caption": [mention(GONE)]}}, lines, 0)
        self.assertEqual("\n".join(lines).count("@Former Member"), 3, lines)
        self.assertNotIn("@Anonymous", "\n".join(lines))

    def test_a_listed_comment(self):
        comment = {"id": "d1" * 16, "discussion_id": "d2" * 16, "rich_text": [mention(GONE)],
                   "created_by": bare(MEMBER), "created_time": "2026-12-01T09:00:00.000Z"}
        users = types.SimpleNamespace(map=directory().map, name=lambda ref: "Someone")
        api = types.SimpleNamespace(n=0, paginate=lambda *a, **kw: iter([comment]))
        self.assertEqual(Walker(api, users).comments_for("c5" * 16)[0].text, "@Former Member")
        self.assertEqual(refresh._listed_comment(comment, users).text, "@Former Member")

    def test_a_captured_comment(self):
        capture = {"id": "d1" * 16, "discussion_id": "d2" * 16, "text": "@Anonymous",
                   "rich_text": [mention(GONE)], "author_id": MEMBER,
                   "created_time": "2026-12-01T09:00:00.000Z"}
        users = types.SimpleNamespace(map=directory().map, name=lambda ref: "Someone")
        self.assertIn("@Former Member", refresh.captured_bullet("(page-level)", capture, users))


if __name__ == "__main__":
    unittest.main()
