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

    A name the payload embeds is the answer, and is recorded among the names seen
    (`users.seen`, the mirror's `names-seen.json`) for the day the payload stops
    carrying it: Notion sends a user removed from the workspace as a bare id, in a
    people value and in an @-mention alike, and 404s a lookup of it. A reference
    without a name reads the names seen, then the user directory (`users.map`, the
    mirror's `users.json`), where an id mapped to itself is a lookup that failed,
    not a name. Reads and writes of the two maps only: rendering never resolves
    users via the API (`users.name` is for metadata and comment authors).

    The names seen are not put in the directory because it is read the other way
    round too: a tool that writes a people property resolves a typed name to an id
    through it, and refuses a name two ids carry. Every guest and former account of
    a member recorded there under the member's name would make that name unusable.
    A `users` with no `seen` (such a tool's own) records nothing."""
    seen = getattr(users, "seen", None)
    uid = ref.get("id", "")
    name = ref.get("name")
    if name:
        if seen is not None and uid:
            seen[uid] = name
        return name
    kept = (seen or {}).get(uid) or (getattr(users, "map", None) or {}).get(uid)
    return kept if kept and kept != uid else ""
