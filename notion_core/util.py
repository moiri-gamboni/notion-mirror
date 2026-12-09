"""The primitives the rest of `notion_core` shares: time, id spelling, the run log, a
user's name.

Small on purpose. These are here because `api`, `flatten`, `walker` and `runcfg` all
need one or two of them and none of them owns the others — not because a `util` module
is a good idea in general. `refresh.py` re-imports the first four, so a mirror script
still reads them off `refresh.`.
"""
import datetime as dt
import sys


UTC = dt.timezone.utc


def undash(i):
    return (i or "").replace("-", "")


def dashed(i):
    i = undash(i)
    return f"{i[0:8]}-{i[8:12]}-{i[12:16]}-{i[16:20]}-{i[20:32]}" if len(i) == 32 else i


def log(msg):
    sys.stderr.write(f"[{dt.datetime.now(UTC).strftime('%H:%M:%S')}] {msg}\n")
    sys.stderr.flush()


def user_name(ref, users):
    """The name of a user reference (`{"id": …, "name": …}`), or `""` when none is known.

    A name the payload embeds is the answer, and is recorded in the user directory
    (`users.map`, the mirror's `users.json`) for the day the payload stops carrying
    it: Notion sends a user removed from the workspace as a bare id, in a people
    value and in an @-mention alike, and 404s a lookup of it. A reference without a
    name reads the directory. An id the directory maps to itself is a lookup that
    failed, not a name. A map read and write only: rendering never resolves users
    via the API (`users.name` is for metadata and comment authors)."""
    names = getattr(users, "map", None)
    uid = ref.get("id", "")
    name = ref.get("name")
    if name:
        if names is not None and uid:
            names[uid] = name
        return name
    kept = (names or {}).get(uid)
    return kept if kept and kept != uid else ""
