"""Single-controller SQLite journal and consistent local backups."""

from __future__ import annotations

from contextlib import closing, contextmanager
from dataclasses import dataclass
import fcntl
from hashlib import sha256
import os
from pathlib import Path
import re
import sqlite3
import stat
import tempfile
from urllib.parse import urlsplit

from .dispatch import DispatchError, safe_id


TERMINAL = ("completed", "failed", "cancelled", "incomplete")
SCHEMA = """
CREATE TABLE operations (
    operation_id TEXT PRIMARY KEY, server_key TEXT NOT NULL,
    host_id TEXT NOT NULL, agent_id TEXT NOT NULL, harness TEXT NOT NULL,
    stage TEXT NOT NULL, session_id TEXT, item_id TEXT, pending_id TEXT,
    response_id TEXT
);
CREATE TABLE reservations (
    server_key TEXT NOT NULL, session_id TEXT NOT NULL,
    operation_id TEXT NOT NULL UNIQUE REFERENCES operations(operation_id),
    PRIMARY KEY (server_key, session_id)
);
PRAGMA user_version=1;
"""


@dataclass(frozen=True)
class Receipt:
    operation_id: str
    host_id: str
    agent_id: str
    harness: str
    stage: str
    session_id: str | None
    item_id: str | None
    pending_id: str | None
    response_id: str | None

    def public(self, *, recovery=False):
        stage = self.stage
        if recovery:
            stage = {"creating": "unknown_create", "sending": "unknown_send"}.get(stage, stage)
        return {**vars(self), "stage": stage}


def _server_key(server):
    url = urlsplit(server)
    origin = (url.scheme, url.hostname, url.port or 443, url.path.rstrip("/"))
    return sha256(repr(origin).encode()).hexdigest()


class Journal:
    def __init__(self, db, server):
        self.db = db
        self.key = _server_key(server)
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("BEGIN IMMEDIATE")
        with db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version == 0 and not db.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone():
                for statement in SCHEMA.split(";"):
                    if statement.strip():
                        db.execute(statement)
            elif version != 1:
                raise DispatchError("unsupported journal schema")

    def get(self, op):
        data = self.db.execute(
            "SELECT operation_id,host_id,agent_id,harness,stage,session_id,item_id,pending_id,response_id "
            "FROM operations WHERE operation_id=? AND server_key=?", (op, self.key),
        ).fetchone()
        return Receipt(*data) if data else None

    def claim(self, target, harness, session_id):
        with self.db:
            cursor = self.db.execute(
                "INSERT OR IGNORE INTO operations VALUES (?,?,?,?,?,'claimed',?,?,NULL,NULL)",
                (target.operation_id, self.key, target.host_id, target.agent_id, harness, session_id, None),
            )
            if cursor.rowcount != 1:
                raise DispatchError("operation already recorded; use dispatch status")

    def advance(self, op, previous, stage, *, session_id=None, item_id=None, pending_id=None):
        with self.db:
            cursor = self.db.execute(
                "UPDATE operations SET stage=?, session_id=COALESCE(?,session_id), item_id=?, pending_id=? "
                "WHERE operation_id=? AND server_key=? AND stage=?",
                (stage, session_id, item_id, pending_id, op, self.key, previous),
            )
            if cursor.rowcount != 1:
                raise DispatchError("operation state changed; use dispatch status")
        return self.get(op)

    def begin_send(self, op, session_id):
        with self.db:
            cursor = self.db.execute(
                "INSERT OR IGNORE INTO reservations VALUES (?,?,?)", (self.key, session_id, op),
            )
            if cursor.rowcount != 1:
                raise DispatchError("Session turn already reserved")
            cursor = self.db.execute(
                "UPDATE operations SET stage='sending' "
                "WHERE operation_id=? AND server_key=? AND stage='created' AND session_id=?",
                (op, self.key, session_id),
            )
            if cursor.rowcount != 1:
                raise DispatchError("operation state changed; use dispatch status")

    def finish(self, receipt, result):
        if (
            not result.get("completion_verified")
            or result.get("status") not in TERMINAL
            or not safe_id(result.get("response_id"))
            or (result.get("session_id"), result.get("item_id")) != (receipt.session_id, receipt.item_id)
        ):
            return
        with self.db:
            cursor = self.db.execute(
                "UPDATE operations SET stage=?,response_id=? WHERE operation_id=? "
                "AND server_key=? AND stage='accepted' AND session_id=? AND item_id=?",
                (result["status"], result["response_id"], receipt.operation_id,
                 self.key, receipt.session_id, receipt.item_id),
            )
            if cursor.rowcount:
                self.db.execute(
                    "DELETE FROM reservations WHERE server_key=? AND session_id=? AND operation_id=?",
                    (self.key, receipt.session_id, receipt.operation_id),
                )


def state_path():
    base = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    if not base.is_absolute():
        raise DispatchError("journal state requires an absolute directory")
    candidate = base / "omnigent-ctl"
    if candidate.is_symlink():
        raise DispatchError("journal state directory must not be a symlink")
    root = candidate.resolve()
    temporary = (Path("/tmp"), Path("/var/tmp"), Path("/run"), Path(tempfile.gettempdir()).resolve())
    if any(root.is_relative_to(path) for path in temporary) or any(
        (path / ".git").exists() or path.name == "omnigent-ctl-deploy"
        for path in (root, *root.parents)
    ):
        raise DispatchError("journal requires persistent state outside checkouts and releases")
    return root


def _private_dir(path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    st = path.lstat()
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) != 0o700:
        raise DispatchError("journal directory must be owned by the current user with mode 0700")


def _private_file(path, *, exclusive=False):
    flags = os.O_NOFOLLOW | os.O_RDWR | os.O_CREAT
    if exclusive:
        flags |= os.O_EXCL
    fd = os.open(path, flags, 0o600)
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) != 0o600:
        os.close(fd)
        raise DispatchError("journal file must be owned by the current user with mode 0600")
    return fd


@contextmanager
def _file_lock(root, mode):
    _private_dir(root)
    with os.fdopen(_private_file(root / "journal.lock"), "r+b") as lock:
        fcntl.flock(lock, mode | fcntl.LOCK_NB)
        yield


@contextmanager
def open_journal(root, server):
    with _file_lock(root, fcntl.LOCK_SH):
        path = root / "journal.sqlite3"
        os.close(_private_file(path))
        with closing(sqlite3.connect(path, timeout=8)) as db:
            if db.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
                raise DispatchError("journal WAL unavailable")
            db.execute("PRAGMA synchronous=FULL")
            yield Journal(db, server)


def _backup_path(root, name):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,100}\.sqlite3", name):
        raise DispatchError("invalid backup name")
    destination = root / "backups"
    _private_dir(destination)
    return destination / name


def _copy(db, path):
    os.close(_private_file(path, exclusive=True))
    try:
        with closing(sqlite3.connect(path)) as destination:
            db.backup(destination)
            destination.execute("PRAGMA journal_mode=DELETE")
            if destination.execute("PRAGMA quick_check").fetchone() != ("ok",):
                raise DispatchError("journal backup integrity check failed")
    except BaseException:
        path.unlink(missing_ok=True)
        raise


def backup(root, name):
    if not (root / "journal.sqlite3").is_file():
        raise DispatchError("journal unavailable")
    with open_journal(root, "https://example.invalid") as journal:
        destination = _backup_path(root, name)
        with tempfile.TemporaryDirectory(dir=destination.parent) as directory:
            staging = Path(directory) / "journal.sqlite3"
            _copy(journal.db, staging)
            os.link(staging, destination)
    return {"backup": name, "integrity": "ok"}


def restore(root, name):
    with _file_lock(root, fcntl.LOCK_EX):
        target = root / "journal.sqlite3"
        if any((root / ("journal.sqlite3" + suffix)).exists() for suffix in ("", "-wal", "-shm")):
            raise DispatchError("restore requires an absent journal and sidecars")
        source = _backup_path(root, name)
        st = source.lstat()
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) != 0o600:
            raise DispatchError("private backup required")
        with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as original:
            if original.execute("PRAGMA user_version").fetchone() != (1,):
                raise DispatchError("unsupported backup schema")
            with tempfile.TemporaryDirectory(dir=root) as directory:
                staging = Path(directory) / "journal.sqlite3"
                _copy(original, staging)
                os.link(staging, target)
    return {"restored": name, "integrity": "ok"}
