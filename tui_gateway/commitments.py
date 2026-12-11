"""Profile-owned commitments. No run-completion hook can close one.

SQLite transactions couple revision/history/reminder writes. Reminders are durable
inbox records, not transient push events, so reconnect/restart cannot lose them.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import time
import uuid

STATUSES = frozenset({"needs_you", "working", "waiting", "closed", "dropped"})
TEXT_FIELDS = frozenset({"desired_result", "completion_evidence", "completion_criteria", "next_action", "next_actor", "revisit_rule", "scope"})
EDITABLE = TEXT_FIELDS | {"status", "revisit_at"}
_ACTION = re.compile(r"^(?:please\s+)?(?:build|implement|fix|create|write|find|research|prepare|send|schedule|book|test|review|make|help me)\b", re.IGNORECASE)
_FOLLOWUP = re.compile(r"^(?:continue|resume|try again|keep going|yes|do it)[.!\s]*$", re.IGNORECASE)


class CommitmentStore:
    def __init__(self, home: Path):
        self.path = Path(home) / "commitments.sqlite3"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connection() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS commitments (
                    id TEXT PRIMARY KEY, source_session_id TEXT NOT NULL,
                    fingerprint TEXT NOT NULL, revision INTEGER NOT NULL,
                    body TEXT NOT NULL, UNIQUE(source_session_id, fingerprint));
                CREATE TABLE IF NOT EXISTS commitment_history (
                    commitment_id TEXT NOT NULL, revision INTEGER NOT NULL,
                    body TEXT NOT NULL, PRIMARY KEY(commitment_id, revision));
                CREATE TABLE IF NOT EXISTS commitment_reminders (
                    commitment_id TEXT NOT NULL, due REAL NOT NULL, created_at REAL NOT NULL,
                    PRIMARY KEY(commitment_id, due));
                CREATE TABLE IF NOT EXISTS commitment_progress_updates (
                    commitment_id TEXT NOT NULL, update_id TEXT NOT NULL,
                    source_session_id TEXT NOT NULL, text TEXT NOT NULL, created_at REAL NOT NULL,
                    PRIMARY KEY(commitment_id, update_id));
            """)
        self.path.chmod(0o600)

    @contextmanager
    def connection(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def list(self):
        with self.connection() as db:
            return [json.loads(row[0]) for row in db.execute("SELECT body FROM commitments ORDER BY rowid DESC")]

    def get(self, commitment_id):
        with self.connection() as db:
            return self._get(db, commitment_id)

    @staticmethod
    def _get(db, commitment_id):
        row = db.execute("SELECT body FROM commitments WHERE id=?", (commitment_id,)).fetchone()
        if row is None:
            raise ValueError("commitment not found")
        return json.loads(row[0])

    @staticmethod
    def _save(db, item):
        body = json.dumps(item)
        db.execute("UPDATE commitments SET revision=?,body=? WHERE id=?", (item["revision"], body, item["commitment_id"]))
        db.execute("INSERT INTO commitment_history VALUES (?,?,?)", (item["commitment_id"], item["revision"], body))

    def capture(self, source_session_id: str, prompt: str):
        if not isinstance(source_session_id, str) or not source_session_id.strip():
            raise ValueError("source_session_id required")
        if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 100000:
            raise ValueError("prompt must contain 1–100000 characters")
        text = prompt.strip()
        fingerprint = hashlib.sha256(" ".join(text.lower().split()).encode()).hexdigest()
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if _FOLLOWUP.fullmatch(text):
                rows = db.execute("SELECT body FROM commitments WHERE source_session_id=? ORDER BY rowid DESC", (source_session_id,))
                return next((item for row in rows if (item := json.loads(row[0]))["status"] not in {"closed", "dropped"}), None)
            if not _ACTION.match(text):
                return None
            existing = db.execute("SELECT body FROM commitments WHERE source_session_id=? AND fingerprint=?", (source_session_id, fingerprint)).fetchone()
            if existing:
                return json.loads(existing[0])
            now = time.time()
            item = dict(commitment_id=uuid.uuid4().hex, source_session_id=source_session_id,
                        desired_result=text[:4000], completion_evidence="", completion_criteria="Provide observable evidence that the requested result is achieved", next_action="Work toward the requested result",
                        next_actor="assistant", revisit_rule="Review in one day unless edited", scope="Original request only; no additional permissions granted",
                        status="working", revisit_at=now + 86400, revision=1, created_at=now, updated_at=now)
            db.execute("INSERT INTO commitments VALUES (?,?,?,?,?)", (item["commitment_id"], source_session_id, fingerprint, 1, json.dumps(item)))
            db.execute("INSERT INTO commitment_history VALUES (?,?,?)", (item["commitment_id"], 1, json.dumps(item)))
            return item

    def update(self, commitment_id, revision, changes):
        if not isinstance(changes, dict) or not changes or set(changes) - EDITABLE:
            raise ValueError("unknown or empty changes")
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            item = self._get(db, commitment_id)
            if type(revision) is not int or revision != item["revision"]:
                raise ValueError("revision conflict; refresh before editing")
            for key, value in changes.items():
                if key in TEXT_FIELDS and (not isinstance(value, str) or len(value) > 4000):
                    raise ValueError(f"invalid {key}")
                if key == "status" and (not isinstance(value, str) or value not in STATUSES):
                    raise ValueError("invalid status")
                if key == "revisit_at" and value is not None:
                    import math
                    if type(value) not in (float, int) or not math.isfinite(value) or value < 0:
                        raise ValueError("invalid revisit_at")
            item.update(changes)
            if any(not item[key].strip() for key in ("desired_result", "completion_criteria", "next_actor")):
                raise ValueError("result, completion criteria and next actor required")
            if item["status"] == "closed" and not item["completion_evidence"].strip():
                raise ValueError("completion evidence required to close")
            if item["status"] in {"closed", "dropped"}:
                item["revisit_at"] = None
            item["revision"] += 1
            item["updated_at"] = time.time()
            self._save(db, item)
            return item

    def sweep(self, now=None):
        now = time.time() if now is None else now
        count = 0
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            for row in db.execute("SELECT body FROM commitments").fetchall():
                item = json.loads(row[0])
                due = item["revisit_at"]
                if item["status"] in {"closed", "dropped"} or due is None or due > now:
                    continue
                inserted = db.execute("INSERT OR IGNORE INTO commitment_reminders VALUES (?,?,?)", (item["commitment_id"], due, now)).rowcount
                if not inserted:
                    continue
                item.update(status="needs_you", revision=item["revision"] + 1, updated_at=now)
                self._save(db, item)
                count += 1
        return count

    def history(self, commitment_id):
        with self.connection() as db:
            self._get(db, commitment_id)
            return [json.loads(row[0]) for row in db.execute("SELECT body FROM commitment_history WHERE commitment_id=? ORDER BY revision", (commitment_id,))]

    def reminders(self):
        with self.connection() as db:
            return [dict(row) for row in db.execute("SELECT * FROM commitment_reminders ORDER BY created_at")]

    def publish_progress(self, commitment_id, source_session_id, update_id, text):
        for field, value, limit in (("commitment_id", commitment_id, 128),
                                    ("source_session_id", source_session_id, 256),
                                    ("update_id", update_id, 128), ("text", text, 4000)):
            if not isinstance(value, str) or len(value) > limit or not value.strip():
                raise ValueError(f"{field} must be nonblank and at most {limit} characters")
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            item = self._get(db, commitment_id)
            if item["source_session_id"] != source_session_id:
                raise ValueError("commitment source mismatch")
            row = db.execute("SELECT * FROM commitment_progress_updates WHERE commitment_id=? AND update_id=?",
                             (commitment_id, update_id)).fetchone()
            if row is not None:
                if row["text"] != text:
                    raise ValueError("update_id already used with different text")
                return dict(row)
            occurrence = dict(commitment_id=commitment_id, update_id=update_id,
                              source_session_id=source_session_id, text=text, created_at=time.time())
            db.execute("INSERT INTO commitment_progress_updates VALUES "
                       "(:commitment_id, :update_id, :source_session_id, :text, :created_at)", occurrence)
            return occurrence

    def progress_updates(self):
        with self.connection() as db:
            return [dict(row) for row in db.execute("SELECT * FROM commitment_progress_updates ORDER BY rowid")]
