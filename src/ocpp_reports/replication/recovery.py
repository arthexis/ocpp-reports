"""Private satellite recovery. No schema migration, credentials or network I/O."""
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
import hashlib
import os
import sqlite3
import stat
import time


@dataclass(frozen=True)
class Pair:
    warehouse_sha256: str
    state_sha256: str
    before_first_ack: bool


def _require(ok):
    if not ok:
        raise ValueError("unverified Reports recovery pair")


def _remaining(deadline):
    left = deadline - time.monotonic()
    if not 0 < left < float("inf"):
        raise TimeoutError("Reports recovery deadline")
    return left


def _identity(path):
    st = path.lstat()
    _require(path.is_absolute() and path.resolve(strict=True) == path
             and stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and st.st_size > 0)
    return st.st_dev, st.st_ino, st.st_uid, st.st_gid, st.st_mode


def _digest(path, deadline):
    identity = _identity(path)
    before = path.stat().st_ctime_ns
    _require(not any(os.path.lexists(str(path) + s) for s in ("-journal", "-wal", "-shm")))
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while block := stream.read(1024 * 1024):
            _remaining(deadline)
            digest.update(block)
    _require(_identity(path) == identity and path.stat().st_ctime_ns == before)
    return digest.hexdigest()


def _copy(source, destination, deadline):
    _worker(source, destination, deadline)


def _worker(source, destination, deadline):
    # The caller and concurrent application writers retain their own access.
    # Only the fresh worker gets a restricted write view.
    import json
    import subprocess
    import sys
    try:
        child = subprocess.run([sys.executable, "-IB", str(Path(__file__).resolve())],
                               input=json.dumps([str(source), str(destination), deadline]).encode(),
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               timeout=_remaining(deadline))
    except subprocess.TimeoutExpired as exc:
        raise TimeoutError("Reports snapshot worker deadline") from exc
    if child.returncode == 72:
        raise RuntimeError("Reports read-only snapshot sandbox unavailable")
    if child.returncode != 0:
        raise RuntimeError("Reports isolated snapshot incomplete")


def _restrict_writes(directory):
    """Linux Landlock ABI 3+, limited to the private capture directory."""
    import ctypes
    import platform
    import sys
    if sys.platform != "linux" or platform.machine() not in ("x86_64", "aarch64"):
        raise RuntimeError("unsupported snapshot platform")
    libc = ctypes.CDLL(None, use_errno=True)
    create, add, restrict = 444, 445, 446
    if libc.syscall(create, None, 0, 1) < 3:
        raise RuntimeError("Landlock ABI 3 required")
    # WRITE_FILE, REMOVE_DIR through MAKE_SYM, REFER and TRUNCATE.
    rights = (1 << 1) | sum(1 << bit for bit in range(4, 15))
    attr = ctypes.c_uint64(rights)
    ruleset = libc.syscall(create, ctypes.byref(attr), ctypes.sizeof(attr), 0)
    if ruleset < 0:
        raise RuntimeError("Landlock ruleset unavailable")
    class Below(ctypes.Structure):
        _pack_ = 1
        _fields_ = [("allowed_access", ctypes.c_uint64), ("parent_fd", ctypes.c_int)]
    try:
        fd = os.open(directory, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            # Allow regular SQLite files, rollback journals and unlink only here.
            rule = Below((1 << 1) | (1 << 5) | (1 << 8) | (1 << 14), fd)
            if (libc.syscall(add, ruleset, 1, ctypes.byref(rule), 0) != 0
                    or libc.prctl(38, 1, 0, 0, 0) != 0
                    or libc.syscall(restrict, ruleset, 0) != 0):
                raise RuntimeError("cannot restrict snapshot writes")
        finally:
            os.close(fd)
    finally:
        os.close(ruleset)


def _restricted_copy(source, destination, deadline):
    _require(destination.parent not in source.parents)
    # Never use immutable=1 to read a live WAL. Avoid opening a dormant
    # WAL-mode database that would need to create missing auxiliary files.
    with source.open("rb") as stream:
        header = stream.read(20)
    _require(len(header)==20 and header[:16]==b"SQLite format 3\x00")
    if header[18]==2 or header[19]==2:
        for suffix in ("-wal","-shm"):
            info = Path(str(source)+suffix).lstat()
            _require(stat.S_ISREG(info.st_mode) and info.st_nlink==1)
    # A fresh private destination is never promoted to a live DB here.
    fd = os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(fd)
    with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True,
                                 timeout=min(1, _remaining(deadline)))) as src:
        with closing(sqlite3.connect(destination)) as out:
            src.backup(out, pages=128, sleep=0.05,
                       progress=lambda *_: _remaining(deadline))
            _require(out.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",))
    with destination.open("rb") as stream:
        os.fsync(stream.fileno())


def _open(path, deadline):
    db = sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)
    db.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
    db.execute("PRAGMA trusted_schema=OFF")
    return db


def _one(db, sql, parameters=()):
    rows = db.execute(sql, parameters).fetchmany(2)
    _require(len(rows) == 1)
    return rows[0]


def _validate(warehouse, state, node_id, deadline, before_first_ack):
    _require(type(node_id) is str and node_id.strip())
    with closing(_open(warehouse, deadline)) as db, closing(_open(state, deadline)) as ack:
        for connection in (db, ack):
            _require(_one(connection, "PRAGMA integrity_check") == ("ok",))
            _require(connection.execute("PRAGMA foreign_key_check").fetchone() is None)
        source, position = _one(db, "SELECT source_id,cursor FROM sources")
        _require(type(source) is str and source and type(position) is int and position >= 0)
        _require(_one(ack, "SELECT node_id,evidence_source FROM source_bindings") == (node_id, source))
        _require(_one(db, "SELECT COALESCE(MAX(event_id),0) FROM events WHERE source_id=?",
                      (source,)) == (position,))
        _require(db.execute("SELECT 1 FROM events WHERE source_id<>? LIMIT 1",(source,)).fetchone() is None)
        _require(db.execute("SELECT 1 FROM replication_changes WHERE source_id<>? LIMIT 1",
                            (source,)).fetchone() is None)
        table = ack.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='forward_cursors'")
        found = table.fetchone() is not None
        _require(type(before_first_ack) is bool and found != before_first_ack)
        if found:
            rows = ack.execute("SELECT source_id,sequence FROM forward_cursors").fetchmany(2)
            _require(len(rows)==1 and rows[0][0]==node_id)
            if rows:
                sequence = rows[0][1]
                _require(type(sequence) is int and sequence >= 0)
                if sequence:
                    _require(_one(db, "SELECT source_id FROM replication_changes WHERE sequence=?",
                                  (sequence,)) == (source,))
        # The forwarder permits a bound source before its first acknowledgment.
        # Preserve missing rows verbatim. Never synthesize a cursor or release a hold.
    _remaining(deadline)


def verify_pair(warehouse, state, *, node_id, expected, deadline):
    """Check isolated standalone files only. Never a grant to resume forwarding."""
    warehouse, state = Path(warehouse), Path(state)
    _require(isinstance(expected, Pair))
    _require(Pair(_digest(warehouse, deadline), _digest(state, deadline), expected.before_first_ack) == expected)
    _validate(warehouse, state, node_id, deadline, expected.before_first_ack)


def _new_directory(destination):
    parent = destination.parent.lstat()
    _require(destination.parent.resolve(strict=True)==destination.parent
             and stat.S_ISDIR(parent.st_mode) and parent.st_uid==os.geteuid()
             and not parent.st_mode & 0o077)
    destination.mkdir(mode=0o700)


def capture_pair(warehouse, state, destination, *, node_id, deadline, before_first_ack=False):
    """Capture acknowledged position first and the append-only warehouse second.

    Caller supplies active bindings and excludes destructive reseed, rotation
    and migration. Ordinary ingestion and acknowledged forwarding can continue.
    """
    warehouse, state, destination = map(Path, (warehouse, state, destination))
    _remaining(deadline)
    identities = _identity(warehouse), _identity(state)
    _require(identities[0][:2] != identities[1][:2])
    _new_directory(destination)
    saved = destination/"warehouse.sqlite"
    cursor = destination/"forwarder.sqlite"
    _copy(state, cursor, deadline)
    _copy(warehouse, saved, deadline)
    _require(identities == (_identity(warehouse), _identity(state)))
    _validate(saved, cursor, node_id, deadline, before_first_ack)
    pair = Pair(_digest(saved, deadline), _digest(cursor, deadline), before_first_ack)
    fd = os.open(destination, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    return pair


def restore_pair(source, destination, *, node_id, expected, deadline):
    """Replay into a fresh, isolated directory. No activation or upstream claims."""
    source = Path(source)
    warehouse, state = source/"warehouse.sqlite", source/"forwarder.sqlite"
    verify_pair(warehouse, state, node_id=node_id, expected=expected, deadline=deadline)
    destination = Path(destination)
    _new_directory(destination)
    for path in (warehouse,state):
        fd = os.open(destination/path.name, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd,"wb") as out, path.open("rb") as stream:
            while block := stream.read(1024*1024):
                _remaining(deadline)
                out.write(block)
            out.flush()
            os.fsync(out.fileno())
    verify_pair(destination/warehouse.name,destination/state.name,node_id=node_id,
                expected=expected,deadline=deadline)
    return expected


if __name__ == "__main__":
    import json
    import sys
    src_name, dst_name, end = json.load(sys.stdin)
    try:
        _restrict_writes(Path(dst_name).parent)
    except (RuntimeError, OSError):
        sys.exit(72)
    _restricted_copy(Path(src_name), Path(dst_name), end)
