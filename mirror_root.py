"""Where the mirror is — the one answer, for the engine modules and the shell.

The mirror's location is configuration, not something a file can derive from its own
position: the engine lives in its own clone, and the mirror is a git repository on
whatever volume the deployment put it. `$NOTION_MIRROR` names it, either in the
environment or in `~/.config/notion-mirror/env` (a `KEY=VALUE` file; `env.d/*.env` beside
it is how a second deployer ships a value next to the box's own file without editing it).

Refusing matters more here than answering. `refresh.py` and every standalone writer
`makedirs` whatever they are handed, so an off-by-one directory does not raise — it
*materialises* an empty parallel mirror, and every detector stays green. So `mirror_dir()`
asserts a fingerprint (`workspace/_databases`, which only a built mirror carries) and
raises `MirrorError` with the three facts the reader needs: what root was tried, how it was
arrived at, and what to do. There is no best-effort return path.

Nothing is asserted at import: the dead-man reader (`rows_status.py`) imports this module
*because* something may be broken, and resolves on use.

No caching: the environment and the files are re-read on every call. Tests, cron lines and
`refresh.sh` all change `$NOTION_MIRROR` under a live process, and two `isdir` calls are
cheaper than reasoning about when a memo goes stale.
"""
import errno
import glob
import os
import stat
import sys
import tempfile

ENV = "NOTION_MIRROR"
ENV_FILE = os.path.expanduser("~/.config/notion-mirror/env")
ENV_DIR = os.path.expanduser("~/.config/notion-mirror/env.d")

#: The directory only a built mirror carries: a scratch tree, an empty mount point and a
#: mistyped path all lack it.
FINGERPRINT = "workspace/_databases"

# --- well-known state filenames ---------------------------------------------
# Bare names, joined by the caller onto `state_dir()`. They live beside the resolver rather
# than in `paths.py` (which re-exports them) because the dead-man reader needs them without
# asserting the mirror: importing `paths` is what asserts it.
#: The receiver's append-only comment log.
CAPTURE = "webhook-comments-capture.jsonl"
ROWS_STATUS = "rows-refresh-status.json"
USERS = "users.json"
#: uuid -> the name a payload last carried for that user (`notion_core.util.user_name`).
NAMES_SEEN = "names-seen.json"
#: The receiver's files (`webhook_folder` says where they are): the signing secret, the event
#: log (its size-capped segments are `<name>.1` to `.3`), the capture log above, the probe
#: queue and the file the engine renames it to while it drains it, the capture watermark and
#: the database events.
WEBHOOK_SECRET = "webhook-secret"
EVENTS = "webhook-events.jsonl"
PROPS_QUEUE = "props-probe-queue.json"
PROPS_PROCESSING = "props-probe-queue.processing.json"
OFFSET = "webhook-capture-offset.json"
DB_EVENTS = "webhook-db-events.json"
#: The receiver's own folder under the state folder, on a machine that has made one.
WEBHOOK_DIR = "webhook"


class MirrorError(RuntimeError):
    """The configured root is not a mirror, or nothing is configured. Carries the full
    refusal message."""


def config(key, env=None):
    """The value of `key`: the environment, else the last `KEY=VALUE` line for it across
    the env file and then `env.d/*.env` in sorted order; `None` when nowhere.

    Quotes around the value are stripped, `#` comment lines, a leading `export ` and a
    leading `~` in a path are tolerated, so a file a shell could `source` reads the same
    here (a trailing `# comment` on a value line is the one shell form that does not: it
    becomes part of the value). An empty environment value counts as unset.
    """
    return _lookup(key, env)[0]


def _lookup(key, env):
    env = os.environ if env is None else env
    if env.get(key):
        return env[key], f"${key}"
    value, source = None, None
    for path in [ENV_FILE] + sorted(glob.glob(os.path.join(ENV_DIR, "*.env"))):
        found = _read_kv(path, key)
        if found is not None:
            value, source = found, f"{key} in {path}"
    return value, source


def _read_kv(path, key):
    """The last value assigned to `key` in one env file, or `None`. A missing file is an
    ordinary state (a fresh install, no `env.d/`), not an error — but a dangling symlink
    is: a deploy linked the file before its target existed, and reading it as absent
    would silently unset every key it carries."""
    try:
        with open(path, encoding="utf-8") as f:
            lines = f.read().splitlines()
    except FileNotFoundError:
        if os.path.islink(path):
            raise MirrorError(
                f"notion-mirror: {path} is a symlink to {os.readlink(path)}, which does "
                f"not exist\n"
                f"  fix:         re-run the deploy, or remove the link") from None
        return None
    value = None
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        line = line.removeprefix("export ").lstrip()
        name, sep, raw = line.partition("=")
        if not sep or name.strip() != key:
            continue
        raw = raw.strip()
        if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "\"'":
            raw = raw[1:-1]
        value = raw
    return value


def mirror_dir(env=None):
    """The mirror directory: the realpath of `$NOTION_MIRROR`, asserting the fingerprint.

    `realpath` because the mirror is typically reached through a mount point or a symlink,
    and every caller — the shell's `cd`, git's top-level check, the lock's `fstat` — has to
    agree on one spelling. Raises `MirrorError` rather than returning a wrong-but-existing
    path.
    """
    configured, how = _lookup(ENV, env)
    if not configured:
        raise MirrorError(_unconfigured())
    root = os.path.realpath(os.path.expanduser(configured))
    if not os.path.isdir(os.path.join(root, *FINGERPRINT.split("/"))):
        raise MirrorError(_refusal(root, how))
    return root


def state_dir(root=None):
    """`<mirror>/_meta/state` — the engine's run state, the receiver's files, the markers."""
    return os.path.join(root or mirror_dir(), "_meta", "state")


def webhook_folder(state):
    """Where the receiver's files are: `<state>/webhook` when that is a directory, else
    `state` itself.

    A machine that runs the receiver as an account of its own makes the folder and lets
    that account write it and nothing else of the mirror: the owner's jobs open the files
    of the state folder by fixed names, and a link planted there would be followed with
    the owner's rights. A machine that runs the receiver as the owner keeps its files in
    `state`. The receiver and everything that reads its files ask this one question of the
    same directory, so they cannot disagree; a setting would have to reach a sandboxed
    unit and every cron line, timer and hand-run tool, and a mismatch would split the
    files without a sound.
    """
    folder = os.path.join(state, WEBHOOK_DIR)
    return folder if os.path.isdir(folder) else state


def webhook_file(state, name):
    """The path of the receiver's file `name` (one of the constants above) for `state`."""
    return os.path.join(webhook_folder(state), name)


class LinkRefused(OSError):
    """Something other than a regular file stands where one of the receiver's files should
    be: a symbolic link, a FIFO, a directory."""


def open_no_follow(path, mode="r", **kwargs):
    """`open(path, mode)` for mode "r", "rb" or "a" that opens a regular file or nothing.

    The receiver's account can plant what it likes in its folder, so every open of one of
    its files by the owner's side goes through here: a job that followed a link would read
    or append to whatever it points at with the owner's rights, and one that opened a FIFO
    would wait for a writer that never comes, holding the mirror lock. A missing file is
    still `FileNotFoundError`; a link, dangling or not, or anything else that is not a
    regular file is `LinkRefused` naming it.
    """
    flags = {"r": os.O_RDONLY, "rb": os.O_RDONLY,
             "a": os.O_WRONLY | os.O_APPEND | os.O_CREAT}[mode]
    try:
        # O_NONBLOCK: the open of a FIFO returns at once; on a regular file it changes nothing.
        fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o666)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise LinkRefused(f"{path} is a symbolic link") from None
        if exc.errno in (errno.ENXIO, errno.EISDIR):  # a FIFO or a directory, opened to append
            raise LinkRefused(f"{path} is not a regular file") from None
        raise
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise LinkRefused(f"{path} is not a regular file")
    return os.fdopen(fd, mode, **kwargs)


def open_for_tool(path, mode="r", **kwargs):
    """`open_no_follow` for a hand-run tool: a link ends the run with a message naming it."""
    try:
        return open_no_follow(path, mode, **kwargs)
    except LinkRefused as exc:
        sys.exit(f"notion-mirror: {exc}; refusing to {'append to' if mode == 'a' else 'read'} it")


def replace_file(path, data, mode_from):
    """Replace `path` with `data` (bytes) through a new file made beside it and renamed over.

    The temporary file has an unpredictable name, never `<name>.tmp`, which the receiver's
    account could have planted as a link, and the rename replaces a link at `path` rather
    than writing through it. The new file takes the permission bits of `mode_from`: in a
    folder with a default ACL the group bits are the mask of the named entries, so this is
    what keeps the receiver's write access to the file.
    """
    folder, name = os.path.split(path)
    fd, tmp = tempfile.mkstemp(dir=folder, prefix=f".{name}.")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            # By descriptor, not by name: the account can swap the name for a link.
            os.fchmod(f.fileno(), stat.S_IMODE(os.lstat(mode_from).st_mode))
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)  # no half-made file left in a folder the account reads
        raise


def _unconfigured():
    return (f"notion-mirror: no mirror configured — ${ENV} is unset and {ENV_FILE}"
            f" has no {ENV} line\n"
            f"  resolved as: ${ENV}, then {ENV_FILE} and {ENV_DIR}/*.env\n"
            f"  missing:     {ENV}\n"
            f"  fix:         export {ENV}=/path/to/mirror, or write"
            f" {ENV}=/path/to/mirror to {ENV_FILE}")


def _refusal(root, how):
    """The one refusal message, parameterized on the three facts a reader needs.

    A message that does not name its own cause gets misread, and this one is read by
    someone whose cron job just refused at 03:00: what root was tried, how that root was
    arrived at, what was not there, and what to do about it.

    One case is not a wrong root at all: the directory exists but holds no mirror yet. That
    is a cold start, not a misconfiguration, and its fix is `init` — so an extra line names
    it, rather than leaving the reader to re-point a variable that is already correct.
    """
    init_hint = ("\n  cold start:  the directory exists but holds no mirror yet — run"
                 " refresh.sh init\n"
                 "               to create the skeleton, then refresh.sh daily for the"
                 " first (full, hours-long) refresh") if os.path.isdir(root) else ""
    return (f"notion-mirror: {root} is not a Notion mirror\n"
            f"  resolved as: {how}\n"
            f"  missing:     {FINGERPRINT}\n"
            f"  fix:         export {ENV}=/path/to/mirror, or set {ENV} in {ENV_FILE}"
            f"{init_hint}")


def main(argv):
    """`python3 mirror_root.py [--unchecked]` — how `refresh.sh` gets the Python answer.

    Bare prints the checked mirror; `--unchecked` prints the configured value without the
    fingerprint, which is what `init` needs: the one command that runs before the mirror
    exists. Both refuse with exit 2 and the message on stderr.
    """
    if argv[1:] not in ([], ["--unchecked"]):
        print(f"notion-mirror: usage: {os.path.basename(argv[0])} [--unchecked]",
              file=sys.stderr)
        return 2
    try:
        if argv[1:]:
            configured = config(ENV)
            if not configured:
                raise MirrorError(_unconfigured())
            print(os.path.expanduser(configured))
        else:
            print(mirror_dir())
    except MirrorError as exc:
        print(exc, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
