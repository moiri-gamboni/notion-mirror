#!/usr/bin/env python3
"""Notion webhook receiver for the mirror.

Listens on 127.0.0.1:8098 behind whatever public reverse proxy or tunnel the
deployment puts in front of it. Three jobs:

1. Subscription handshake: Notion POSTs {"verification_token": ...} once when a
   subscription is created — persist it (it doubles as the HMAC signing secret)
   and ntfy it so the human can complete verification in the integration UI. The
   request is unauthenticated, so it is honoured only while no secret is stored: a
   later one is refused (409), and a new subscription starts by deleting the secret file.
2. Event intake: validate X-Notion-Signature (HMAC-SHA256 of the raw body with
   the verification token), append the event to webhook-events.jsonl, and route
   database lifecycle and property events to their queues.
3. Capture thread: within ~a minute of a comment event, fetch the comment
   thread's content via the REST API (comments are capture-before-resolve: the
   API only returns open comments, so fetching promptly is what makes later
   resolution non-destructive) and append it, with its block anchor text and
   containing page, to webhook-comments-capture.jsonl. The daily refresh folds
   captures into the mirror without re-reading the page.

Stateless besides its files (the secret, the event log, the capture log, the capture
watermark and the two queues); safe to restart any time. Events are at-most-once from
Notion's side — the daily sweep remains the reconciliation backstop.

The files are in `<mirror>/_meta/state/webhook` when that directory exists, else in
`_meta/state` (`mirror_root.webhook_folder`; the engine makes the same choice). That
folder must already exist: `main` asserts it and refuses to start otherwise, and nothing
here creates it. The individual files are still created on first write — the capture file
has no other creator, so a fresh workspace would deadlock waiting for one — but the
directory is the mount point's business, and creating it under an unmounted volume would
hide every capture the moment it mounts.
"""
import datetime as dt
import getpass
import hashlib
import hmac
import json
import os
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import mirror_root

try:
    import paths
except mirror_root.MirrorError as e:
    # `paths` asserts the mirror at import (deliberately), so an unmounted volume
    # would otherwise present as a traceback; the refusal already says how to fix it.
    sys.stderr.write(f"refusing to start: {e}\n")
    sys.exit(1)
import refresh
from notion_core.runcfg import claude_config_token

STATE = paths.STATE
# Where this receiver's files are: `<state>/webhook` on a machine that runs it as an account
# of its own (the account writes that folder and nothing else of the mirror), else the state
# folder itself. The engine asks the same question of the same directory.
WEBHOOK = mirror_root.webhook_folder(STATE)
TOKEN_FILE = os.path.join(WEBHOOK, paths.WEBHOOK_SECRET)
EVENTS = os.path.join(WEBHOOK, paths.EVENTS)
CAPTURE = os.path.join(WEBHOOK, paths.CAPTURE)
# Never probe-queue.json: refresh.py rewrites that file wholesale from memory at
# end of run, so anything appended here during a multi-hour nightly would be
# erased. A separate file makes that structurally impossible.
PROPS_QUEUE = os.path.join(WEBHOOK, paths.PROPS_QUEUE)
# base URL lives in refresh.Api; only the API version is ours to pin here
VER = refresh.VER_LATEST
PORT = 8098
PATH_PREFIX = "/notion"

#: The longest line `Handler.log_message` writes, and the characters it escapes there.
LOG_LINE_MAX = 2000
_ESCAPE_CONTROL = {c: f"\\x{c:02x}" for c in [*range(32), 127]}

_lock = threading.Lock()
OFFSET = os.path.join(WEBHOOK, paths.OFFSET)
DB_EVENTS = os.path.join(WEBHOOK, paths.DB_EVENTS)

# Requests/second this process paces itself to. The integration token's ~3 rps
# average is shared with the nightly mirror (3.0) and tasksync (2.0); every
# client honours Retry-After, so contention costs latency, never data.
RPS = 2.0

# Event-log rotation: ~1.6 MB/day observed, so 32 MB is ~20 days per segment and
# 3 segments ~60 days of retained history — well past the 24h liveness alarm.
EVENTS_MAX_BYTES = 32 * 1024 * 1024
EVENTS_SEGMENTS = 3

# Transient-failure retries before an event is abandoned. A failing event holds
# the watermark and is retried once per capture tick, so this bounds how long one
# bad event blocks every event behind it: 6 ticks of 45s is roughly 4.5 minutes.
CAPTURE_MAX_ATTEMPTS = 6

# One ntfy per bucket per hour; further ones are counted and reported on the next
# send, so a systemic Notion outage produces one message an hour, not one per page.
NTFY_COOLDOWN_S = 3600
_ntfy_last = {}
_ntfy_suppressed = {}

# page.content_updated / created / moved / deleted are logged and nothing more:
# each moves the page's last_edited_time, which the nightly's per-database row
# query and full page search already diff, so the same night re-walks the page
# either way. (They used to mark the page for a priority probe, which the row
# sweep then repeated, since the probe never recorded the new timestamp.)
#
# page.properties_updated goes to its own queue and probe kind: one GET,
# re-render the property table and the CSV line, never the body. Its payload
# carries property ids only (Notion stating the body did NOT change), and it is
# 77% of all events; at ~1 request per changed page it is affordable, and
# property changes reach the mirror in about an hour rather than about a day.
PROPS_PROBE_EVENTS = ("page.properties_updated",)


def log(msg):
    sys.stderr.write(f"[{dt.datetime.now(dt.timezone.utc).strftime('%H:%M:%S')}] {msg}\n")
    sys.stderr.flush()


def notion_token():
    """`$NOTION_TOKEN`, else the Notion MCP server's token in Claude's `.claude.json` under
    `$CLAUDE_CONFIG_DIR` (default `~/.claude`). Raises when neither is there; `main`
    calls it once before serving so that failure refuses the start.

    Never set NOTION_TOKEN via `Environment=` in the unit file: that file is
    world-readable and lives in git. The config it falls back to is `0600`, which is
    the point — the token is readable by this user either way, so the question is only
    whether it also sits in a tracked file.
    """
    tok = os.environ.get("NOTION_TOKEN")
    if tok:
        return tok
    cfg = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")
    return claude_config_token(os.path.join(cfg, ".claude.json"))


def ntfy(title, message, priority="default"):
    try:
        tok = ""
        tp = os.path.expanduser("~/services/.ntfy-token")
        if os.path.exists(tp):
            tok = open(tp).read().strip()
        req = urllib.request.Request(
            f"http://localhost:2586/claude-{getpass.getuser()}",
            data=message.encode(), method="POST",
            headers={"Title": title, "Priority": priority,
                     **({"Authorization": f"Bearer {tok}"} if tok else {})})
        urllib.request.urlopen(req, timeout=5).read()
    except Exception as e:  # noqa: BLE001 - notification failure is never fatal
        log(f"ntfy failed: {e}")


def ntfy_throttled(bucket, title, message, priority="default"):
    """ntfy with a per-bucket cooldown. Returns True if it actually sent."""
    with _lock:
        now = time.monotonic()
        if now - _ntfy_last.get(bucket, -NTFY_COOLDOWN_S) < NTFY_COOLDOWN_S:
            _ntfy_suppressed[bucket] = _ntfy_suppressed.get(bucket, 0) + 1
            return False
        _ntfy_last[bucket] = now
        extra = _ntfy_suppressed.pop(bucket, 0)
    if extra:
        message += f"\n(+{extra} more since the last alert on this)"
    ntfy(title, message, priority)
    return True


_api = None


def api():
    """Lazily built so importing this module needs no token on disk."""
    global _api
    with _lock:
        if _api is None:
            _api = refresh.Api(notion_token(), RPS)
        return _api


def api_get(path, params=None):
    return api().get(path, params=params, ver=VER)


def plain(rts):
    return "".join(x.get("plain_text", "") for x in rts or [])


def jappend(path, obj):
    with open(path, "a") as f:
        f.write(json.dumps(obj, ensure_ascii=False) + "\n")


def add_props_probe(pid):
    """Queue a property-only probe, deduped by page id.

    This event class is 77% of traffic and a busy row emits one per edit, so
    without the dedupe the queue would grow faster than any drain empties it.
    Read-modify-write through the same atomic temp-file-plus-replace pattern as
    the other queues; this process is the only writer of new entries."""
    pid = pid.replace("-", "")
    with _lock:
        try:
            cur = json.load(open(PROPS_QUEUE))
        except (OSError, json.JSONDecodeError):
            cur = []
        if not isinstance(cur, list):
            cur = []
        if any(isinstance(e, dict) and e.get("row") == pid for e in cur):
            return
        cur.append({"kind": "props_probe", "row": pid})
        with open(PROPS_QUEUE + ".tmp", "w") as f:
            json.dump(cur, f)
        os.replace(PROPS_QUEUE + ".tmp", PROPS_QUEUE)


def route_event(etype, ent, data):
    """Non-comment events -> the queue that will act on them.

    Comment events are absent on purpose: they are consumed durably from the
    events log by capture_loop."""
    if not ent.get("id"):
        return
    if etype.startswith(("database.", "data_source.")):
        record_db_event(ent["id"], etype, (data or {}).get("parent"))
    elif etype in PROPS_PROBE_EVENTS:
        # Only rows: a props probe re-renders a property table and a CSV line,
        # and a page that is not a database row has neither. Three of the first
        # 21,977 properties_updated events observed named a page parent, and
        # every one of those would have cost a request to learn there was
        # nothing to render.
        if ((data or {}).get("parent") or {}).get("type") == "database":
            add_props_probe(ent["id"])


def record_db_event(eid, etype, parent):
    """database.* / data_source.* lifecycle events -> consumed by the daily
    engine (deleted -> strike seed; created -> same-day capture)."""
    with _lock:
        try:
            cur = json.load(open(DB_EVENTS))
        except (OSError, json.JSONDecodeError):
            cur = {}
        cur[eid.replace("-", "")] = {
            "type": etype, "at": dt.datetime.now(dt.timezone.utc).isoformat(),
            "parent": str((parent or {}).get("id", "")).replace("-", ""),
            "parent_type": (parent or {}).get("type", "")}
        with open(DB_EVENTS + ".tmp", "w") as f:
            json.dump(cur, f)
        os.replace(DB_EVENTS + ".tmp", DB_EVENTS)


def capture_entity(entity_id, entity_type, page_hint=""):
    """Fetch the comment thread on entity_id (a page or block, per the event's
    data.parent) + anchor text; page_hint = the event's data.page_id."""
    anchor = "(page-level)"
    page_id = page_hint or entity_id
    if entity_type == "block":
        b = api_get(f"/blocks/{entity_id}")
        t = b.get("type", "")
        data = b.get(t, {}) or {}
        anchor = (plain(data.get("rich_text")) or f"({t})")[:90]
        if not page_hint:
            # climb to the containing page (bounded)
            cur = b
            for _ in range(6):
                par = cur.get("parent", {}) or {}
                pt = par.get("type", "")
                if pt == "page_id":
                    page_id = par["page_id"]
                    break
                if pt == "block_id":
                    cur = api_get(f"/blocks/{par['block_id']}")
                    continue
                page_id = entity_id if pt not in ("database_id",) else par.get(pt, entity_id)
                break
    comments = []
    cur = None
    while True:
        params = {"block_id": entity_id, "page_size": 100}
        if cur:
            params["start_cursor"] = cur
        d = api_get("/comments", params)
        for c in d.get("results", []):
            comments.append({
                # `rich_md` keeps @-mention targets as followable links. Rendered
                # with no user map, so a removed user's mention reads "@Anonymous"
                # here: the fold renders `rich_text` below itself, with the map
                # (`refresh.captured_text`), and reads this string only for a
                # record that has none.
                "id": c.get("id"), "text": refresh.rich_md(c.get("rich_text")),
                # Raw items alongside the flattened text: for a block-anchored
                # comment this capture is the only channel it ever travels, so
                # dropping mention targets and hrefs here loses them permanently.
                # Additive — records written before 2026-08-06 have no such key.
                "rich_text": c.get("rich_text") or [],
                "author_id": (c.get("created_by") or {}).get("id", ""),
                "created_time": c.get("created_time", ""),
                "discussion_id": c.get("discussion_id", "")})
        if not d.get("has_more"):
            break
        cur = d.get("next_cursor")
    jappend(CAPTURE, {"captured_at": dt.datetime.now(dt.timezone.utc).isoformat(),
                      "entity_id": entity_id.replace("-", ""), "entity_type": entity_type,
                      "page_id": str(page_id).replace("-", ""), "anchor": anchor,
                      "comments": comments})
    log(f"captured {len(comments)} comment(s) on {entity_type} {entity_id[:8]} (page {str(page_id)[:8]})")


def abandoned(page_id, entity_id, why):
    """A comment thread this receiver will never capture. The mirror's ~6-day
    rolling shard is the only remaining channel and reaches it only while the
    thread is still unresolved; task.md never sees it. An absent comment is
    indistinguishable from no comment, so this path has to be heard."""
    log(f"giving up capture for {str(entity_id)[:8]} (page {str(page_id)[:8]}): {why}")
    ntfy_throttled(
        "capture-give-up", "Notion webhook: comment capture abandoned",
        f"page {page_id}\nentity {entity_id}\n{why}\n"
        "The thread is unrecoverable here once it is resolved.", "high")


def read_offset():
    st = {"offset": 0, "attempts": {}}
    try:
        with open(OFFSET) as f:
            st.update(json.load(f))
    except (OSError, json.JSONDecodeError):
        pass
    return st


def write_offset(st):
    with open(OFFSET + ".tmp", "w") as f:
        json.dump(st, f)
    os.replace(OFFSET + ".tmp", OFFSET)


def maybe_rotate_events():
    """Size-cap webhook-events.jsonl, handing the capture watermark over.

    Only rotates when the watermark sits exactly at EOF with no pending retries,
    which makes the handover simply offset -> 0: every byte of the outgoing
    segment has already been captured, so nothing is skipped and nothing is
    replayed. Rotating while the reader is behind would either skip the tail or
    (worse) leave the watermark past the end of a fresh file, where the capture
    loop reads nothing and logs success forever.

    Offset is written BEFORE the rename on purpose: a crash between the two then
    replays a drained segment (captures are id-deduped downstream), whereas the
    other order strands the watermark past EOF and silently stops capture.
    """
    with _lock:
        try:
            size = os.path.getsize(EVENTS)
        except OSError:
            return False
        if size < EVENTS_MAX_BYTES:
            return False
        st = read_offset()
        if st.get("offset") != size or st.get("attempts"):
            log(f"events log {size}B over cap but capture is {size - st.get('offset', 0)}B "
                f"behind ({len(st.get('attempts') or {})} retrying) — deferring rotation")
            return False
        st["offset"] = 0
        write_offset(st)
        for i in range(EVENTS_SEGMENTS, 0, -1):
            src = EVENTS if i == 1 else f"{EVENTS}.{i - 1}"
            if os.path.exists(src):
                os.replace(src, f"{EVENTS}.{i}")  # segment EVENTS_SEGMENTS falls off
        log(f"rotated events log at {size}B, keeping {EVENTS_SEGMENTS} segments")
        return True


def capture_tick():
    """One pass over the un-captured tail of the events log.

    Durable capture: driven by the persisted events log + a byte-offset
    watermark, so restarts replay anything un-captured (capture-before-resolve
    must survive crashes). Transient failures (429/5xx/network) retry next tick
    with a bounded attempt count; permanent ones (401/403/404) are skipped."""
    st = read_offset()
    if not os.path.exists(EVENTS):
        return
    size = os.path.getsize(EVENTS)
    if st["offset"] > size:
        # Unreachable via rotation (the handover writes 0 before renaming), so
        # this means the state was corrupted from outside — a hand-edited or
        # restored file. Left alone the loop seeks past EOF, reads nothing and
        # reports success every 45s. Clamp to EOF so new events keep flowing and
        # say so loudly; what the gap contained is not knowable from here.
        log(f"capture watermark {st['offset']} is past EOF {size} — clamping")
        ntfy_throttled("offset-past-eof", "Notion webhook: capture watermark past EOF",
                       f"offset {st['offset']} > events log {size}; clamped to EOF. "
                       "Events between the two were never captured — reconcile from "
                       "the mirror's comment sweep.", "high")
        st["offset"] = size
        write_offset(st)
    advanced = False
    with open(EVENTS) as f:
        f.seek(st["offset"])
        while True:
            ln = f.readline()
            if not ln:
                break
            if not ln.endswith("\n"):  # partial line mid-append; retry next tick
                break
            try:
                e = json.loads(ln)
            except json.JSONDecodeError:
                st["offset"] = f.tell()
                advanced = True
                continue
            etype = e.get("type", "")
            ent = e.get("entity") or {}
            if not etype.startswith("comment.") or not ent.get("id"):
                st["offset"] = f.tell()
                advanced = True
                continue
            # comment events: the ENTITY is the comment; the thread lives on
            # data.parent (page or block), containing page = data.page_id
            d = e.get("data") or {}
            parent = d.get("parent") or {}
            target = str(parent.get("id") or ent.get("id", ""))
            ttype = "block" if parent.get("type") == "block" else "page"
            key = target
            page = str(d.get("page_id") or target)
            try:
                capture_entity(target, ttype if parent.get("id") else "",
                               page_hint=str(d.get("page_id") or ""))
                st["attempts"].pop(key, None)
                st["offset"] = f.tell()
                advanced = True
            except refresh.ApiError as ex:
                if ex.code in (401, 403, 404, 400):
                    abandoned(page, key, f"permanent capture failure {ex.code}")
                    st["attempts"].pop(key, None)
                    st["offset"] = f.tell()
                    advanced = True
                    continue
                st["attempts"][key] = st["attempts"].get(key, 0) + 1
                if st["attempts"][key] > CAPTURE_MAX_ATTEMPTS:
                    abandoned(page, key, f"{st['attempts'][key]} attempts exhausted (HTTP {ex.code})")
                    st["attempts"].pop(key, None)
                    st["offset"] = f.tell()
                    advanced = True
                    continue
                log(f"transient capture failure ({ex.code}) for {key[:8]} — will retry")
                break  # hold the watermark; retry this event next tick
            except Exception as ex:  # noqa: BLE001 - network etc: transient
                st["attempts"][key] = st["attempts"].get(key, 0) + 1
                if st["attempts"][key] > CAPTURE_MAX_ATTEMPTS:
                    abandoned(page, key, f"{st['attempts'][key]} attempts exhausted: {ex}")
                    st["attempts"].pop(key, None)
                    st["offset"] = f.tell()
                    advanced = True
                    continue
                log(f"transient capture failure for {key[:8]}: {ex} — will retry")
                break
    if advanced or st["attempts"]:
        write_offset(st)
    maybe_rotate_events()


def capture_loop():
    while True:
        time.sleep(45)
        try:
            capture_tick()
        except Exception as ex:  # noqa: BLE001 - an unguarded raise here ends the
            # thread while the HTTP side keeps 200-ing Notion: capture would stop
            # permanently and look exactly like a quiet week.
            log(f"capture tick failed: {ex}")
            ntfy_throttled("capture-tick", "Notion webhook: capture tick failed",
                           f"{type(ex).__name__}: {ex}", "high")


def is_storable_token(token):
    """A non-blank string the secret file can hold. JSON can carry a string UTF-8 cannot
    encode (a lone `\\ud800` escape), which would leave an empty secret file behind."""
    if not isinstance(token, str) or not token.strip():
        return False
    try:
        token.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def store_verification_token(token):
    """Persist `token` as the signing secret, only while none is stored; True if it was.

    The handshake arrives unauthenticated, so a stored secret must never be replaced by
    it: whoever could replace the key could sign events and lock Notion out. Under `_lock`
    a second first token cannot see the file between its creation and its write, so of
    several simultaneous ones exactly one wins and none is written over another. The
    file is also created exclusively, and an empty one (a first write that died before
    writing) is filled in place.

    It is created `0o640`, not `0o600`: where the receiver's folder carries a default ACL
    (a machine that runs it as an account of its own), the group bits of the creation mode
    become the mask of the owner's named entry, so the owner can read the token with a plain
    `cat` to paste into Notion's Verify dialog. Elsewhere the file is the user's own either way.
    """
    with _lock:
        try:
            with open(TOKEN_FILE) as f:
                if f.read().strip():
                    return False
            flags = os.O_WRONLY | os.O_TRUNC
        except FileNotFoundError:
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        try:
            fd = os.open(TOKEN_FILE, flags, 0o640)
        except FileExistsError:
            return False
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(token)
        return True


class Handler(BaseHTTPRequestHandler):
    server_version = "notion-mirror-hooks"

    def log_message(self, fmt, *args):
        """Route the server's own lines (each request, each refused one) to our logger.

        They carry the client's request line. The journal starts a new record at a newline
        or a NUL and after 48K, and whoever reads it by how a record starts (a health check
        relaying this receiver's notices) must never meet a record that starts with a
        client's bytes: the line is cut and its control characters are escaped.
        """
        log((fmt % args)[:LOG_LINE_MAX].translate(_ESCAPE_CONTROL))

    def _respond(self, code, body=b"ok"):
        self.send_response(code)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self._respond(200 if self.path.startswith(PATH_PREFIX) else 404, b"notion-mirror webhook receiver")

    def do_POST(self):
        if not self.path.startswith(PATH_PREFIX):
            return self._respond(404, b"not found")
        try:
            n = int(self.headers.get("Content-Length", 0))
        except ValueError:
            n = -1
        if n < 0:  # no size: answered, not left to a traceback that would print the header
            return self._respond(400, b"bad length")
        if n > 1_000_000:
            return self._respond(413, b"too large")
        body = self.rfile.read(n)
        try:
            payload = json.loads(body)
        except json.JSONDecodeError:
            return self._respond(400, b"bad json")
        if not isinstance(payload, dict):
            return self._respond(400, b"bad json")

        # one-time subscription handshake
        if "verification_token" in payload:
            token = payload["verification_token"]
            if not is_storable_token(token):
                return self._respond(400, b"bad verification token")
            if not store_verification_token(token):
                log("verification token refused: a secret is already stored; to accept a new "
                    f"subscription, delete {TOKEN_FILE}, then create the subscription")
                return self._respond(409, b"secret already stored")
            log("verification token received and stored")
            ntfy("Notion webhook: verification token received",
                 "Stored on the server. Return to the integration's webhook settings and "
                 "click Verify — Notion checks the endpoint echo automatically; if it asks "
                 f"for the token, it's in {TOKEN_FILE}.", "high")
            return self._respond(200)

        # signature check on real events
        try:
            with open(TOKEN_FILE) as f:
                secret = f.read().strip()
        except OSError:
            secret = ""
        if not secret:
            # an empty file is no secret: HMAC would accept an event signed with an empty key
            log("event received but no verification token stored yet — rejecting")
            return self._respond(401, b"no secret")
        expect = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
        got = self.headers.get("X-Notion-Signature", "")
        if not hmac.compare_digest(expect, got):
            log("signature mismatch — rejecting")
            return self._respond(401, b"bad signature")

        etype = payload.get("type", "")
        ent = payload.get("entity", {}) or {}
        # under _lock so an append can never land between rotation's watermark
        # write and its rename, which would drop the event
        with _lock:
            jappend(EVENTS, {"received_at": dt.datetime.now(dt.timezone.utc).isoformat(),
                             "type": etype, "entity": ent, "timestamp": payload.get("timestamp"),
                             "data": payload.get("data")})
        route_event(etype, ent, payload.get("data") or {})
        self._respond(200)


def main():
    # The folder the files go in is asserted, never created. This process is a daemon
    # started by systemd against a `nofail` bind mount: if `notion/` is not mounted,
    # creating the directory would put captures — the only copy of a block-anchored comment
    # thread — under the mount point, where the mount hides them and the drain never sees
    # them. Refusing to start is what makes that a restart loop the unit reports.
    if not os.path.isdir(WEBHOOK):
        log(f"refusing to start: {WEBHOOK} is not a directory "
            "(is the mirror volume mounted?)")
        return 1
    # The token is read here, once, and not lazily on the first comment event: read
    # there, a missing config lands in the capture loop's transient branch, is retried
    # to the cap, and the thread is abandoned while the unit reports healthy.
    try:
        notion_token()
    except (OSError, KeyError, ValueError) as e:
        log(f"refusing to start: no Notion token — {e!r} "
            "(set NOTION_TOKEN or CLAUDE_CONFIG_DIR)")
        return 1
    threading.Thread(target=capture_loop, daemon=True).start()
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    log(f"listening on 127.0.0.1:{PORT}{PATH_PREFIX}")
    srv.serve_forever()


if __name__ == "__main__":
    sys.exit(main())
