"""A person removed from the workspace keeps the name the mirror last saw.

Notion returns a removed user's people value, and a created_by or last_edited_by
naming them, as a bare `{"object": "user", "id": …}`, and `GET /users/{id}` 404s.
The user directory (`users.json`) still holds the name it saw while they were a
member, so a cell reads that before falling back to the raw uuid. It is a map
read, never a lookup: a cell must not cost an API request.

Payload shapes follow a live Tasks-DB query of 2026-10-21, ids invented.
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from notion_core.flatten import cell  # noqa: E402


def fake_id(c):
    """A dashed id of one repeated character, the shape Notion gives a user id."""
    return "-".join(c * n for n in (8, 4, 4, 4, 12))


GONE, UNKNOWN, MEMBER = fake_id("1"), fake_id("6"), fake_id("a")


class Directory:
    """The `users` both toolchains pass: a `.map` of uuid -> display name, and a
    `name()` that may call the API, which a cell must never reach for."""

    def __init__(self, mapping):
        self.map = dict(mapping)

    def name(self, ref):
        raise AssertionError("a cell asked the user directory for a lookup")


def people(*items):
    return {"type": "people", "people": list(items)}


def bare(uid):
    return {"object": "user", "id": uid}


class RemovedUsers(unittest.TestCase):
    users = Directory({GONE: "Former Member", MEMBER: "Old Name"})

    def test_a_bare_person_renders_the_name_the_directory_keeps(self):
        self.assertEqual(cell(people(bare(GONE)), self.users), "Former Member")

    def test_created_by_and_last_edited_by_read_the_directory_too(self):
        for t in ("created_by", "last_edited_by"):
            self.assertEqual(cell({"type": t, t: bare(GONE)}, self.users), "Former Member", t)

    def test_an_embedded_name_wins_over_the_directory(self):
        named = {"object": "user", "id": MEMBER, "name": "New Name"}
        self.assertEqual(cell(people(named, bare(GONE)), self.users), "New Name, Former Member")
        self.assertEqual(cell({"type": "created_by", "created_by": named}, self.users), "New Name")

    def test_an_id_the_directory_does_not_know_stays_the_raw_uuid(self):
        self.assertEqual(cell(people(bare(UNKNOWN)), self.users), UNKNOWN)
        self.assertEqual(cell({"type": "created_by", "created_by": bare(UNKNOWN)}, self.users), UNKNOWN)

    def test_users_without_a_map_render_the_raw_uuid_as_before(self):
        class NameOnly:
            def name(self, ref):
                raise AssertionError("a cell asked the user directory for a lookup")

        for users in (None, NameOnly()):
            self.assertEqual(cell(people(bare(GONE)), users), GONE)


if __name__ == "__main__":
    unittest.main()
