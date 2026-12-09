#!/usr/bin/env python3
"""Names of removed users, read back from the mirror's own git history.

Notion sends a user removed from the workspace as a bare id, and the engine shows
the name it kept from the time the payloads still carried it (`names-seen.json`,
or `users.json`). A user who was removed before the engine had recorded their name
has none, so their people cells read as raw ids. The mirror's history often still
has the name: the same cell, in a commit made while Notion sent it. This reads it
from there.

For every people cell (`people`, `created_by`, `last_edited_by` columns, by the
database's `_schema.json`) that holds an id without a name, it reads the same row
and column in older commits, the newest commit of each ISO week, newest first, and
takes the name found at the id's position. A cell counts only when it lists as many
people as today and every other person in it reads the same, so a row that was
edited in between is never mistaken for a removal. The first name found is the
newest, and wins.

    python3 names_from_history.py            # report what it finds; writes nothing
    python3 names_from_history.py --apply    # also record the names in names-seen.json

`--apply` takes the mirror's writer lock for the write, since a refresh rewrites
`names-seen.json` when it ends, and adds names only for ids that still have none.
The next refresh renders the cells, and every @-mention of the same users, with
them. Local only: no API request, and nothing in the mirror's working tree is
touched.

Two limits. A cell that was given to someone else who was then removed, both
between two of the commits read, lines up like a removal and names the id after the
earlier person. And a name that itself contains ", " reads as two people, so its
cell never lines up.
"""
import argparse
import collections
import csv
import io
import os
import re
import subprocess
import sys

import mirror_root
import refresh

UUID = re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}")
PEOPLE_TYPES = ("people", "created_by", "last_edited_by")
#: What `flatten.cell` joins the people of one cell with.
SEP = ", "

Found = collections.namedtuple("Found", "names cells other_names commits")


def _git(repo, *args):
    return subprocess.run(["git", "-C", repo, *args], check=True, capture_output=True).stdout


def _rows(text):
    """A CSV's header and its rows by row id."""
    rows = list(csv.reader(io.StringIO(text, newline="")))
    return (rows[0], {r[0]: r for r in rows[1:] if r}) if rows else ([], {})


def _id32(folder):
    """The database id a database's folder name ends with."""
    return os.path.basename(folder).rsplit(" ", 1)[-1]


def nameless_cells(dbs, names):
    """{database id: {(row id, column): cell}} for the people cells on disk that
    hold an id `names` has no name for."""
    out = {}
    for folder in sorted(os.listdir(dbs)) if os.path.isdir(dbs) else []:
        schema = refresh.jload(os.path.join(dbs, folder, "_schema.json"), {})
        props = (schema.get("database") or {}).get("properties") or {}
        people = {name for name, spec in props.items()
                  if isinstance(spec, dict) and spec.get("type") in PEOPLE_TYPES}
        if not people:
            continue
        for f in os.listdir(os.path.join(dbs, folder)):
            if not f.endswith(".csv"):
                continue
            with open(os.path.join(dbs, folder, f), newline="") as fh:
                head, rows = _rows(fh.read())
            for rid, row in rows.items():
                for col, value in zip(head, row):
                    if col in people and any(
                            UUID.fullmatch(t) and names.get(t, t) == t for t in value.split(SEP)):
                        out.setdefault(_id32(folder), {})[(rid, col)] = value
    return out


def names_then(now, then, names):
    """{id: name} for the nameless ids of today's cell `now` that the same cell
    named in the older `then`; empty when the two do not line up person for person."""
    a, b = now.split(SEP), then.split(SEP)
    if len(a) != len(b):
        return {}
    out = {}
    for x, y in zip(a, b):
        if x == y:
            continue
        if not UUID.fullmatch(x) or UUID.fullmatch(y) or not y:
            return {}   # another person changed, or one id replaced another: an edit
        if names.get(x, x) == x:
            out[x] = y
    return out


def weekly_commits(repo):
    """The newest commit of each ISO week, newest first."""
    seen, out = set(), []
    for line in _git(repo, "log", "--format=%H %cd", "--date=format:%G-%V").decode().splitlines():
        sha, week = line.split()
        if week not in seen:
            seen.add(week)
            out.append(sha)
    return out


def find_names(repo, dbs, names):
    """Search the history of the mirror repository `repo` for the names of the ids
    its people cells under `dbs` hold without one in `names` (uuid -> name)."""
    left = nameless_cells(dbs, names)
    cells = collections.Counter(
        t for db in left.values() for value in db.values() for t in set(value.split(SEP))
        if UUID.fullmatch(t) and names.get(t, t) == t)
    seen = collections.defaultdict(list)   # id -> names, newest first
    commits = weekly_commits(repo) if left else []
    read = 0
    for sha in commits:
        if not any(left.values()):
            break
        read += 1
        listing = _git(repo, "ls-tree", "-r", "--name-only", "-z", sha, "--",
                       os.path.relpath(dbs, repo)).decode("utf-8", "replace")
        for path in listing.split("\0"):
            want = left.get(_id32(os.path.dirname(path))) if path.endswith(".csv") else None
            if not want:
                continue
            head, rows = _rows(_git(repo, "show", f"{sha}:{path}").decode("utf-8", "replace"))
            col_at = {name: i for i, name in enumerate(head)}
            for (rid, col), now in list(want.items()):
                row, i = rows.get(rid), col_at.get(col)
                if row is None or i is None or i >= len(row):
                    continue
                got = names_then(now, row[i], names)
                for uid, name in got.items():
                    if name not in seen[uid]:
                        seen[uid].append(name)
                if got and all(t in seen for t in now.split(SEP)
                               if UUID.fullmatch(t) and names.get(t, t) == t):
                    del want[(rid, col)]
    return Found({uid: found[0] for uid, found in seen.items()}, dict(cells),
                 {uid: found[1:] for uid, found in seen.items() if found[1:]}, read)


def main(argv=None, root=None):
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    ap.add_argument("--apply", action="store_true",
                    help="record the names found in names-seen.json (takes the writer lock)")
    args = ap.parse_args(argv)
    root = root or mirror_root.mirror_dir()
    state = mirror_root.state_dir(root)
    seen_path = os.path.join(state, mirror_root.NAMES_SEEN)

    def named():
        """uuid -> name, from both of the engine's maps as they are on disk."""
        return {**refresh.jload(os.path.join(state, mirror_root.USERS), {}),
                **refresh.jload(seen_path, {})}

    found = find_names(root, os.path.join(root, "workspace", "_databases"), named())
    print(f"{len(found.cells)} ids without a name, {sum(found.cells.values())} times in "
          f"people cells; {found.commits} commits read")
    print(f"\n{len(found.names)} named in the mirror's history (id, name, cells today):")
    for uid in sorted(found.names, key=lambda u: -found.cells.get(u, 0)):
        also = f"  (elsewhere: {', '.join(found.other_names[uid])})" if uid in found.other_names else ""
        print(f"  {uid}  {found.names[uid]}  {found.cells.get(uid, 0)}{also}")
    never = sorted((u for u in found.cells if u not in found.names), key=lambda u: -found.cells[u])
    print(f"\n{len(never)} never named there (id, cells today):")
    for uid in never:
        print(f"  {uid}  {found.cells[uid]}")
    if not args.apply:
        print(f"\nNothing written. --apply records the {len(found.names)} names in {seen_path}.")
        return 0
    # The lock only now: reading the history takes minutes and changes nothing, and a
    # refresh refused meanwhile is a refresh lost. Whatever a refresh recorded during
    # the read is on disk by the time the lock is held, and is kept.
    try:
        refresh.take_lock()
    except refresh.MirrorLocked as e:
        print(f"names_from_history.py: {e}", file=sys.stderr)
        return 3
    known = named()
    new = {uid: name for uid, name in found.names.items() if known.get(uid, uid) == uid}
    refresh.jsave(seen_path, {**refresh.jload(seen_path, {}), **new})
    print(f"\n{len(new)} names recorded in {seen_path}; the next refresh renders them.")
    return 0

if __name__ == "__main__":
    sys.exit(main())
