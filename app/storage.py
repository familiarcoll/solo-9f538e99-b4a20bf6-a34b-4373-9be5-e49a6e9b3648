"""SQLite persistence.

Only rows with ``status = 'published'`` define the active configuration;
the active one is the most recent such row.  Failed / infeasible attempts are
kept as an audit trail but never become active, so after any error the
application keeps using the last published whole configuration.

The drill runs single-process (the container uses one gunicorn worker with
threads), so one shared connection guarded by an RLock is sufficient and
avoids connection leaks.  Each method finishes quickly; the slow simulated
device push happens outside the database.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
from datetime import datetime, timezone

SCHEMA = """
CREATE TABLE IF NOT EXISTS revisions (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    version_no    INTEGER,
    status        TEXT NOT NULL,          -- published | no_solution | publish_failed | invalid_rules
    created_at    TEXT NOT NULL,
    simulate_fail INTEGER NOT NULL DEFAULT 0,
    message       TEXT,
    entries       INTEGER,
    cpu_frames    INTEGER,
    hw_limit      INTEGER,
    cpu_limit     INTEGER,
    payload_json  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_revisions_status_id ON revisions(status, id);

CREATE TABLE IF NOT EXISTS replay_runs (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    revision_id    INTEGER,
    created_at     TEXT NOT NULL,
    total_frames   INTEGER,
    cpu_frames     INTEGER,
    hw_frames      INTEGER,
    all_correct    INTEGER NOT NULL DEFAULT 1,
    detail_json    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_replay_runs_rev ON replay_runs(revision_id, id);

-- Content-addressed group detail packages (listening rows + replay flows of
-- one group).  Shared across revisions: a single-group publish only writes the
-- one changed group, every other slot keeps referencing its existing package.
CREATE TABLE IF NOT EXISTS group_details (
    detail_hash TEXT PRIMARY KEY,
    payload_json TEXT NOT NULL,
    created_at  TEXT NOT NULL
);

-- Content-addressed budget summary package blobs (shared across revisions).
CREATE TABLE IF NOT EXISTS budget_blobs (
    package_hash TEXT PRIMARY KEY,
    payload_json  TEXT NOT NULL,
    created_at    TEXT NOT NULL
);

-- Per-revision segment-tree node -> package mapping.  A single-group publish
-- only writes the root-to-leaf path (h+1 rows); every other node is resolved
-- by walking back to the nearest ancestor revision that materialised it.
-- ``base_revision_id`` records where an unchanged node's package came from.
CREATE TABLE IF NOT EXISTS budget_packages (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    revision_id      INTEGER NOT NULL,
    node_range       TEXT NOT NULL,
    kind             TEXT NOT NULL,
    package_hash     TEXT NOT NULL,
    base_revision_id INTEGER,
    created_at       TEXT NOT NULL,
    UNIQUE(revision_id, node_range)
);
CREATE INDEX IF NOT EXISTS idx_budget_rev_node
    ON budget_packages(revision_id, node_range);

-- One row per materialised (grouped) revision: group count, the slot order of
-- group addresses / detail hashes, and the root package hash.
CREATE TABLE IF NOT EXISTS revision_manifests (
    revision_id   INTEGER PRIMARY KEY,
    group_count   INTEGER NOT NULL,
    tree_height   INTEGER NOT NULL,
    slots_json    TEXT NOT NULL,
    root_hash     TEXT,
    created_at    TEXT NOT NULL
);
"""


def content_hash(payload: dict) -> str:
    """Stable SHA-256 content hash of a JSON-serialisable package."""
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


class Storage:
    def __init__(self, db_path: str):
        self.db_path = db_path
        if db_path != ":memory:":
            parent = os.path.dirname(os.path.abspath(db_path))
            os.makedirs(parent, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            db_path, timeout=15, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._init_schema()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(SCHEMA)
            self._conn.commit()

    # ---------------- revisions ----------------

    def insert_revision(self, *, status: str, payload: dict,
                        version_no: int | None = None,
                        message: str | None = None,
                        entries: int | None = None,
                        cpu_frames: int | None = None,
                        hw_limit: int | None = None,
                        cpu_limit: int | None = None,
                        simulate_fail: bool = False) -> int:
        with self._lock:
            cur = self._conn.execute(
                """INSERT INTO revisions
                   (version_no, status, created_at, simulate_fail, message,
                    entries, cpu_frames, hw_limit, cpu_limit, payload_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (version_no, status, utcnow_iso(), 1 if simulate_fail else 0,
                 message, entries, cpu_frames, hw_limit, cpu_limit,
                 json.dumps(payload, ensure_ascii=False)),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def next_version_no(self) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COALESCE(MAX(version_no), 0) + 1 AS v "
                "FROM revisions WHERE status='published'"
            ).fetchone()
            return int(row["v"])

    def get_revision(self, revision_id: int) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM revisions WHERE id = ?", (revision_id,)
            ).fetchone()
        return self._row_to_revision(row) if row else None

    def latest_published(self) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM revisions WHERE status='published' "
                "ORDER BY id DESC LIMIT 1"
            ).fetchone()
        return self._row_to_revision(row) if row else None

    def list_revisions(self, limit: int = 50) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM revisions ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [self._row_to_revision(r) for r in rows]

    @staticmethod
    def _row_to_revision(row: sqlite3.Row) -> dict:
        item = dict(row)
        item["payload"] = json.loads(item.pop("payload_json"))
        return item

    # ---------------- replay runs ----------------

    def insert_replay_run(self, *, revision_id: int | None, detail: dict,
                          total_frames: int, cpu_frames: int,
                          hw_frames: int, all_correct: bool) -> int:
        with self._lock:
            cur = self._conn.execute(
                """INSERT INTO replay_runs
                   (revision_id, created_at, total_frames, cpu_frames,
                    hw_frames, all_correct, detail_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (revision_id, utcnow_iso(), total_frames, cpu_frames,
                 hw_frames, 1 if all_correct else 0,
                 json.dumps(detail, ensure_ascii=False)),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def get_replay_run(self, run_id: int) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM replay_runs WHERE id = ?", (run_id,)
            ).fetchone()
        if not row:
            return None
        item = dict(row)
        item["detail"] = json.loads(item.pop("detail_json"))
        return item

    def list_replay_runs(self, limit: int = 20) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, revision_id, created_at, total_frames, "
                "cpu_frames, hw_frames, all_correct "
                "FROM replay_runs ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(r) for r in rows]

    # ---------------- group detail packages (content addressed) ----------------

    def put_group_detail(self, detail: dict) -> str:
        """Insert a group detail package if new; return its content hash."""
        h = content_hash(detail)
        with self._lock:
            exists = self._conn.execute(
                "SELECT 1 FROM group_details WHERE detail_hash = ?", (h,)
            ).fetchone()
            if not exists:
                self._conn.execute(
                    "INSERT INTO group_details (detail_hash, payload_json, created_at)"
                    " VALUES (?, ?, ?)",
                    (h, json.dumps(detail, ensure_ascii=False), utcnow_iso()))
                self._conn.commit()
        return h

    def get_group_detail(self, detail_hash: str) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT payload_json FROM group_details WHERE detail_hash = ?",
                (detail_hash,)).fetchone()
        return json.loads(row["payload_json"]) if row else None

    def has_group_detail(self, detail_hash: str) -> bool:
        with self._lock:
            return self._conn.execute(
                "SELECT 1 FROM group_details WHERE detail_hash = ?",
                (detail_hash,)).fetchone() is not None

    # ---------------- budget summary packages ----------------

    def put_budget_package(self, revision_id: int, node_range: str,
                           kind: str, package: dict,
                           base_revision_id: int | None = None) -> str:
        """Persist a package blob (content-addressed) and its revision mapping.

        Creates one per-revision node mapping row; identical blobs are shared
        through their content hash.  ``base_revision_id`` marks a node whose
        package was inherited unchanged from an ancestor revision.
        """
        h = content_hash(package)
        with self._lock:
            if not self._conn.execute(
                    "SELECT 1 FROM budget_blobs WHERE package_hash = ?",
                    (h,)).fetchone():
                self._conn.execute(
                    "INSERT INTO budget_blobs (package_hash, payload_json, created_at)"
                    " VALUES (?, ?, ?)",
                    (h, json.dumps(package, ensure_ascii=False), utcnow_iso()))
            self._conn.execute(
                "INSERT OR REPLACE INTO budget_packages"
                " (revision_id, node_range, kind, package_hash,"
                "  base_revision_id, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (revision_id, node_range, kind, h,
                 base_revision_id, utcnow_iso()))
            self._conn.commit()
        return h

    def get_budget_package(self, package_hash: str) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT payload_json FROM budget_blobs WHERE package_hash = ?",
                (package_hash,)).fetchone()
        return json.loads(row["payload_json"]) if row else None

    def budget_package_row_at(self, revision_id: int,
                              node_range: str) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT package_hash, base_revision_id FROM budget_packages"
                " WHERE revision_id = ? AND node_range = ?",
                (revision_id, node_range)).fetchone()
        return dict(row) if row else None

    def budget_package_hash_at(self, revision_id: int,
                               node_range: str) -> str | None:
        row = self.budget_package_row_at(revision_id, node_range)
        return row["package_hash"] if row else None

    def count_budget_packages_for(self, revision_id: int) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS n FROM budget_packages"
                " WHERE revision_id = ?", (revision_id,)).fetchone()
        return int(row["n"])

    # ---------------- revision manifests ----------------

    def put_manifest(self, revision_id: int, group_count: int, tree_height: int,
                     slots: list[dict], root_hash: str | None) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO revision_manifests"
                " (revision_id, group_count, tree_height, slots_json,"
                "  root_hash, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (revision_id, group_count, tree_height,
                 json.dumps(slots, ensure_ascii=False), root_hash, utcnow_iso()))
            self._conn.commit()

    def get_manifest(self, revision_id: int) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM revision_manifests WHERE revision_id = ?",
                (revision_id,)).fetchone()
        if not row:
            return None
        item = dict(row)
        item["slots"] = json.loads(item.pop("slots_json"))
        return item

    # ---------------- multi-row transaction for single-group publish ----------------

    def transaction(self):
        """Context manager bundling several writes into one commit.

        The simulated device push happens *outside* any DB transaction; this
        helper only groups the local writes so a failure leaves the active
        revision and its summaries untouched.
        """
        return _Tx(self)


class _Tx:
    """One explicit SQLite transaction (BEGIN ... COMMIT/ROLLBACK)."""

    def __init__(self, storage: Storage):
        self.storage = storage

    def __enter__(self):
        self.storage._lock.acquire()
        self.storage._conn.execute("BEGIN")
        return self

    def __exit__(self, exc_type, exc, tb):
        try:
            if exc_type is None:
                self.storage._conn.commit()
            else:
                self.storage._conn.rollback()
        finally:
            self.storage._lock.release()
        return False

    # ---- writes usable inside the transaction (no auto-commit) ----

    def insert_revision_row(self, *, status: str, payload: dict,
                            version_no: int | None = None,
                            message: str | None = None,
                            entries: int | None = None,
                            cpu_frames: int | None = None,
                            hw_limit: int | None = None,
                            cpu_limit: int | None = None,
                            simulate_fail: bool = False) -> int:
        conn = self.storage._conn
        cur = conn.execute(
            """INSERT INTO revisions
               (version_no, status, created_at, simulate_fail, message,
                entries, cpu_frames, hw_limit, cpu_limit, payload_json)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (version_no, status, utcnow_iso(), 1 if simulate_fail else 0,
             message, entries, cpu_frames, hw_limit, cpu_limit,
             json.dumps(payload, ensure_ascii=False)))
        return int(cur.lastrowid)

    def put_group_detail(self, detail: dict) -> str:
        h = content_hash(detail)
        conn = self.storage._conn
        if not conn.execute(
                "SELECT 1 FROM group_details WHERE detail_hash = ?",
                (h,)).fetchone():
            conn.execute(
                "INSERT INTO group_details (detail_hash, payload_json, created_at)"
                " VALUES (?, ?, ?)",
                (h, json.dumps(detail, ensure_ascii=False), utcnow_iso()))
        return h

    def put_budget_package(self, revision_id: int, node_range: str,
                           kind: str, package: dict,
                           base_revision_id: int | None = None) -> str:
        h = content_hash(package)
        conn = self.storage._conn
        if not conn.execute(
                "SELECT 1 FROM budget_blobs WHERE package_hash = ?",
                (h,)).fetchone():
            conn.execute(
                "INSERT INTO budget_blobs (package_hash, payload_json, created_at)"
                " VALUES (?, ?, ?)",
                (h, json.dumps(package, ensure_ascii=False), utcnow_iso()))
        conn.execute(
            "INSERT OR REPLACE INTO budget_packages"
            " (revision_id, node_range, kind, package_hash,"
            "  base_revision_id, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (revision_id, node_range, kind, h,
             base_revision_id, utcnow_iso()))
        return h

    def put_manifest(self, revision_id: int, group_count: int, tree_height: int,
                     slots: list[dict], root_hash: str | None) -> None:
        self.storage._conn.execute(
            "INSERT OR REPLACE INTO revision_manifests"
            " (revision_id, group_count, tree_height, slots_json,"
            "  root_hash, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (revision_id, group_count, tree_height,
             json.dumps(slots, ensure_ascii=False), root_hash, utcnow_iso()))
