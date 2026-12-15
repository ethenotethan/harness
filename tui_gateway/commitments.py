"""Profile-owned commitments. No run-completion hook can close one.

SQLite transactions couple revision/history/reminder writes. Reminders are durable
inbox records, not transient push events, so reconnect/restart cannot lose them.
"""
from __future__ import annotations

from contextlib import closing, contextmanager
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import time
import uuid
from dataclasses import dataclass

STATUSES = frozenset({"needs_you", "working", "waiting", "closed", "dropped"})
TEXT_FIELDS = frozenset({"desired_result", "completion_evidence", "completion_criteria", "next_action", "next_actor", "revisit_rule", "scope"})
EDITABLE = TEXT_FIELDS | {"status", "revisit_at"}
_ACTION = re.compile(r"^(?:please\s+)?(?:build|implement|fix|create|write|find|research|prepare|send|schedule|book|test|review|make|help me)\b", re.IGNORECASE)
_FOLLOWUP = re.compile(r"^(?:continue|resume|try again|keep going|yes|do it)[.!\s]*$", re.IGNORECASE)
_DELIVERY = re.compile(r"^(?:please\s+)?send\b", re.IGNORECASE)


class FollowRevisionConflict(ValueError):
    """A different follow decision superseded the caller's snapshot."""


class AssociationConflict(ValueError):
    """The Commitment revision or explicit project/outcome binding changed."""


@dataclass(frozen=True)
class IdleClaim:
    commitment_id: str
    source_session_id: str
    follow_revision: int
    commitment_revision: int
    due: float
    update_id: str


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
                CREATE TABLE IF NOT EXISTS commitment_outcomes (
                    project_key TEXT NOT NULL, outcome_key TEXT NOT NULL, commitment_id TEXT NOT NULL UNIQUE,
                    PRIMARY KEY(project_key, outcome_key));
                CREATE TABLE IF NOT EXISTS commitment_reminders (
                    commitment_id TEXT NOT NULL, due REAL NOT NULL, created_at REAL NOT NULL,
                    PRIMARY KEY(commitment_id, due));
                CREATE TABLE IF NOT EXISTS commitment_progress_updates (
                    commitment_id TEXT NOT NULL, update_id TEXT NOT NULL,
                    source_session_id TEXT NOT NULL, text TEXT NOT NULL, created_at REAL NOT NULL,
                    PRIMARY KEY(commitment_id, update_id));
                CREATE TABLE IF NOT EXISTS commitment_follow (
                    commitment_id TEXT PRIMARY KEY, source_session_id TEXT NOT NULL,
                    enabled INTEGER NOT NULL CHECK(enabled IN (0, 1)),
                    revision INTEGER NOT NULL CHECK(revision > 0), updated_at REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS commitment_idle_attempts (
                    commitment_id TEXT NOT NULL, due REAL NOT NULL, update_id TEXT NOT NULL,
                    PRIMARY KEY(commitment_id, due));
                CREATE TABLE IF NOT EXISTS commitment_idle_dispatches (
                    id TEXT PRIMARY KEY, commitment_id TEXT NOT NULL, source_session_id TEXT NOT NULL,
                    due REAL NOT NULL, started_at REAL NOT NULL, finished_at REAL,
                    state TEXT NOT NULL CHECK(state IN ('dispatched', 'finished_without_progress',
                        'progress_published', 'authorization_lost', 'failed')));
                CREATE INDEX IF NOT EXISTS commitment_idle_dispatches_source
                    ON commitment_idle_dispatches(source_session_id, started_at DESC, id DESC);
                CREATE TABLE IF NOT EXISTS commitment_push_mute (
                    commitment_id TEXT PRIMARY KEY, muted INTEGER NOT NULL, revision INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS commitment_push_pending (
                    id INTEGER PRIMARY KEY, commitment_id TEXT NOT NULL, source_session_id TEXT NOT NULL,
                    kind TEXT NOT NULL, occurrence_key TEXT NOT NULL, created_at REAL NOT NULL,
                    follow_revision INTEGER NOT NULL, mute_revision INTEGER NOT NULL,
                    UNIQUE(commitment_id, kind, occurrence_key));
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

    def capture(self, source_session_id: str, prompt: str, *, automatic: bool = False):
        if not isinstance(source_session_id, str) or not source_session_id.strip():
            raise ValueError("source_session_id required")
        if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 100000:
            raise ValueError("prompt must contain 1–100000 characters")
        text = prompt.strip()
        # Delivery is an execution request, not evidence of unfinished work.
        # Explicit capture remains available when delivery itself is the outcome.
        if automatic and _DELIVERY.match(text):
            return None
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
                self._queue_push(db, item, "needs_attention", repr(float(due)))
                count += 1
        return count

    def history(self, commitment_id):
        with self.connection() as db:
            self._get(db, commitment_id)
            return [json.loads(row[0]) for row in db.execute("SELECT body FROM commitment_history WHERE commitment_id=? ORDER BY revision", (commitment_id,))]

    @staticmethod
    def _check_association_revision(item, revision):
        if type(revision) is not int or item["revision"] != revision:
            raise AssociationConflict("revision conflict; refresh before editing")
        if item["status"] in {"closed", "dropped"}:
            raise ValueError("cannot associate or reconcile a terminal commitment")

    def _save_association_change(self, db, item, changes):
        if any(key not in item or item[key] != value for key, value in changes.items()):
            item.update(changes, revision=item["revision"] + 1, updated_at=time.time())
            self._save(db, item)
        return item

    def associate(self, cid, revision, source, project, outcome, pull_requests):
        from tui_gateway.commitment_github import MAX_PULL_REQUESTS, pull_url

        links = {pull_url(url) for url in pull_requests}
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            item = self._get(db, cid)
            self._check_association_revision(item, revision)
            if "project_key" in item and (item["project_key"], item["outcome_key"]) != (project, outcome):
                raise AssociationConflict("commitment already has a different project/outcome")
            binding = db.execute("SELECT commitment_id FROM commitment_outcomes WHERE project_key=? AND outcome_key=?",
                                 (project, outcome)).fetchone()
            if binding is not None and binding[0] != cid:
                raise AssociationConflict(f"project/outcome already belongs to commitment {binding[0]}")
            db.execute("INSERT OR IGNORE INTO commitment_outcomes VALUES (?,?,?)", (project, outcome, cid))
            prior_links = item.get("pull_requests", [])
            all_links = sorted(set(prior_links) | links)
            primary = item["source_session_id"]
            sources = [primary, *sorted((set(item.get("source_session_ids", [])) | {source}) - {primary})]
            if len(sources) > 16 or len(all_links) > MAX_PULL_REQUESTS:
                raise ValueError("too many associated sources or pull requests")
            by_source = item.get("source_pull_requests", {})
            if links:
                by_source = {**by_source, source: sorted(set(by_source.get(source, [])) | links)}
            changes = dict(
                project_key=project, outcome_key=outcome, source_session_ids=sources,
                pull_requests=all_links, source_pull_requests=by_source,
            )
            if prior_links != all_links and "github_observations" in item:
                changes.update(github_observations=[], github_observed_at=None,
                               blocker="GitHub evidence needs refresh",
                               next_action="Reconcile all associated pull requests", next_actor="user")
            return self._save_association_change(db, item, changes)

    def reconcile(self, cid, revision):
        from tui_gateway.commitment_github import next_step, observe

        item = self.get(cid)
        self._check_association_revision(item, revision)
        if not item.get("pull_requests"):
            raise ValueError("associate pull requests before reconciling")
        observations = observe(item["pull_requests"])
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            item = self._get(db, cid)
            self._check_association_revision(item, revision)
            changes = {"github_observations": observations, **next_step(observations)}
            if observations != item.get("github_observations"):
                changes["github_observed_at"] = time.time()
            return self._save_association_change(db, item, changes)

    def reminders(self):
        with self.connection() as db:
            return [dict(row) for row in db.execute("SELECT * FROM commitment_reminders ORDER BY created_at")]

    @staticmethod
    def _idle_eligible(item, follow, expected_revision):
        due = item['revisit_at']
        return (follow['enabled'] and follow['revision'] == expected_revision
                and item['status'] not in {'closed', 'dropped'}
                and item['next_actor'] == 'assistant' and due is not None and due <= time.time())

    def next_idle_candidate(self, after_id):
        """Read one unattempted due occurrence; this snapshot does not authorize work."""
        with self.connection() as db:
            row = db.execute("""
                SELECT f.commitment_id, f.source_session_id, f.revision, c.revision,
                       json_extract(c.body, '$.revisit_at')
                FROM commitment_follow f JOIN commitments c
                  ON c.id = f.commitment_id AND c.source_session_id = f.source_session_id
                WHERE f.commitment_id > ? AND f.enabled = 1
                  AND json_extract(c.body, '$.next_actor') = 'assistant'
                  AND json_extract(c.body, '$.status') NOT IN ('closed', 'dropped')
                  AND json_extract(c.body, '$.revisit_at') <= ?
                  AND NOT EXISTS (SELECT 1 FROM commitment_idle_attempts a
                    WHERE a.commitment_id = c.id AND a.due = json_extract(c.body, '$.revisit_at'))
                ORDER BY f.commitment_id LIMIT 1
            """, (after_id, time.time())).fetchone()
            return tuple(row) if row is not None else None

    def claim_idle(self, commitment_id, source_session_id, follow_revision, *, expected_occurrence=None,
                   still_available=None):
        """Reserve one attempt per due occurrence, before inference, across processes/restarts."""
        if type(follow_revision) is not int or follow_revision <= 0:
            return None
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            try:
                item = self._get(db, commitment_id)
                follow = self._follow(db, item, source_session_id)
            except ValueError:
                return None
            if (not self._idle_eligible(item, follow, follow_revision)
                    or (expected_occurrence is not None
                        and (item['revision'], item['revisit_at']) != expected_occurrence)
                    or (still_available is not None and not still_available())):
                return None
            claim = IdleClaim(commitment_id, source_session_id, follow_revision, item['revision'],
                              item['revisit_at'], 'idle-' + uuid.uuid4().hex)
            if not db.execute('INSERT OR IGNORE INTO commitment_idle_attempts VALUES (?, ?, ?)',
                              (commitment_id, claim.due, claim.update_id)).rowcount:
                return None
            return claim, item

    def publish_idle_progress(self, claim: IdleClaim, text, *, still_authorized, notify=False):
        return self._publish_progress(claim.commitment_id, claim.source_session_id,
                                      claim.update_id, text, claim=claim, still_authorized=still_authorized,
                                      notify=notify)

    def _idle_claim_current(self, db, item, claim):
        follow = self._follow(db, item, claim.source_session_id)
        return (self._idle_eligible(item, follow, claim.follow_revision)
                and item['revision'] == claim.commitment_revision and item['revisit_at'] == claim.due
                and db.execute('SELECT 1 FROM commitment_idle_attempts '
                               'WHERE commitment_id=? AND due=? AND update_id=?',
                               (claim.commitment_id, claim.due, claim.update_id)).fetchone() is not None)

    def idle_claim_current(self, claim: IdleClaim):
        with self.connection() as db:
            db.execute('BEGIN')
            return self._idle_claim_current(db, self._get(db, claim.commitment_id), claim)

    def start_idle_dispatch(self, claim: IdleClaim, *, still_available):
        """Commit evidence at scheduled runner admission, not at reservation."""
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            item = self._get(db, claim.commitment_id)
            if not self._idle_claim_current(db, item, claim) or not still_available():
                return False
            return bool(db.execute('''
                INSERT OR IGNORE INTO commitment_idle_dispatches
                    (id, commitment_id, source_session_id, due, started_at, state)
                VALUES (?, ?, ?, ?, ?, 'dispatched')
            ''', (claim.update_id, claim.commitment_id, claim.source_session_id, claim.due, time.time())).rowcount)

    def finish_idle_dispatch(self, claim: IdleClaim, *, completed, source_available):
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            authorized = source_available and self._idle_claim_current(db, self._get(db, claim.commitment_id), claim)
            outcome = ('authorization_lost' if not authorized else
                       'finished_without_progress' if completed else 'failed')
            db.execute('''
                UPDATE commitment_idle_dispatches
                SET finished_at = MAX(started_at, ?), state = CASE
                    WHEN EXISTS (SELECT 1 FROM commitment_progress_updates p
                        WHERE p.commitment_id = commitment_idle_dispatches.commitment_id
                          AND p.source_session_id = commitment_idle_dispatches.source_session_id
                          AND p.update_id = commitment_idle_dispatches.id) THEN 'progress_published'
                    ELSE ? END
                WHERE id = ? AND commitment_id = ? AND source_session_id = ? AND finished_at IS NULL
            ''', (time.time(), outcome, claim.update_id, claim.commitment_id, claim.source_session_id))

    @staticmethod
    def origin_snapshot(home: Path, source: str):
        """Read one origin-only snapshot without initializing or upgrading the ledger."""
        from hermes_state_holders import read_only_db_uri

        path = home / 'commitments.sqlite3'
        try:
            db = sqlite3.connect(read_only_db_uri(path), uri=True, timeout=10)
        except sqlite3.OperationalError as exc:
            if exc.sqlite_errorcode != sqlite3.SQLITE_CANTOPEN or path.exists():
                raise
            return dict(commitments=[], reminders=[], progress_updates=[], idle_attempts=[])

        with closing(db):
            db.row_factory = sqlite3.Row
            db.execute('BEGIN')
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}

            def rows(sql, *required):
                # Optional tables may not exist until a writer upgrades an older ledger.
                return db.execute(sql, (source,)) if tables.issuperset(required) else ()

            return {
                'commitments': [json.loads(row[0]) for row in rows('''
                    SELECT body FROM commitments WHERE source_session_id = ? ORDER BY rowid DESC
                ''', 'commitments')],
                'reminders': [dict(row) for row in rows('''
                    SELECT r.* FROM commitment_reminders r JOIN commitments c ON c.id = r.commitment_id
                    WHERE c.source_session_id = ? ORDER BY r.created_at
                ''', 'commitments', 'commitment_reminders')],
                'progress_updates': [dict(row) for row in rows('''
                    SELECT * FROM commitment_progress_updates WHERE source_session_id = ? ORDER BY rowid
                ''', 'commitment_progress_updates')],
                'idle_attempts': [dict(row) for row in rows('''
                    SELECT d.*, p.update_id AS progress_update_id FROM commitment_idle_dispatches d
                    LEFT JOIN commitment_progress_updates p ON p.commitment_id = d.commitment_id
                        AND p.source_session_id = d.source_session_id AND p.update_id = d.id
                    WHERE d.source_session_id = ? ORDER BY d.started_at DESC, d.id DESC LIMIT 100
                ''', 'commitment_idle_dispatches', 'commitment_progress_updates')],
            }

    def publish_progress(self, commitment_id, source_session_id, update_id, text):
        if isinstance(update_id, str) and update_id.startswith('idle-'):
            raise ValueError('idle progress IDs are reserved')
        return self._publish_progress(commitment_id, source_session_id, update_id, text)

    def _publish_progress(self, commitment_id, source_session_id, update_id, text, *,
                          claim=None, still_authorized=None, notify=False):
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
            if claim is not None and (not self._idle_claim_current(db, item, claim)
                                      or still_authorized is None or not still_authorized()):
                raise ValueError('idle progress authorization expired')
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
            if claim is not None and notify:
                self._queue_push(db, item, "progress", update_id)
            return occurrence

    def progress_updates(self):
        with self.connection() as db:
            return [dict(row) for row in db.execute("SELECT * FROM commitment_progress_updates ORDER BY rowid")]

    PUSH_TTL = 300
    _PUSH_LIMIT = 256

    @staticmethod
    def _push_mute(db, cid):
        row = db.execute("SELECT muted, revision FROM commitment_push_mute WHERE commitment_id=?", (cid,)).fetchone()
        return (bool(row[0]), row[1]) if row else (False, 0)

    def push_mute(self, cid, source, *, muted=None):
        with self.connection() as db:
            db.execute("BEGIN" if muted is None else "BEGIN IMMEDIATE")
            if self._get(db, cid)["source_session_id"] != source:
                raise ValueError("commitment source mismatch")
            current, revision = self._push_mute(db, cid)
            if muted is not None and current != muted:
                db.execute("""INSERT INTO commitment_push_mute VALUES (?, ?, ?)
                    ON CONFLICT(commitment_id) DO UPDATE SET muted=excluded.muted, revision=excluded.revision""",
                           (cid, muted, revision + 1))
                return muted
            return current

    def _queue_push(self, db, item, kind, occurrence_key):
        # Called only after a new unique ledger occurrence is inserted, in its transaction.
        # A replay cannot recreate a consumed row. Never scan or backfill old occurrences.
        cid, source = item["commitment_id"], item["source_session_id"]
        follow = self._follow(db, item, source)
        muted, mute_revision = self._push_mute(db, cid)
        if not follow["enabled"] or muted:
            return
        now = time.time()
        db.execute("DELETE FROM commitment_push_pending WHERE created_at <= ?", (now - self.PUSH_TTL,))
        if db.execute("SELECT count(*) FROM commitment_push_pending").fetchone()[0] < self._PUSH_LIMIT:
            db.execute("""INSERT INTO commitment_push_pending
                (commitment_id, source_session_id, kind, occurrence_key, created_at, follow_revision, mute_revision)
                VALUES (?, ?, ?, ?, ?, ?, ?)""",
                       (cid, source, kind, occurrence_key, now, follow["revision"], mute_revision))

    def take_pending_push(self):
        """Claim before I/O: a crash may lose the alert, but never causes a retry."""
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM commitment_push_pending WHERE created_at <= ?", (time.time() - self.PUSH_TTL,))
            row = db.execute("SELECT * FROM commitment_push_pending ORDER BY id LIMIT 1").fetchone()
            if row:
                db.execute("DELETE FROM commitment_push_pending WHERE id=?", (row["id"],))
                return dict(row)
        return None

    def push_current(self, event):
        with self.connection() as db:
            db.execute("BEGIN")
            cid = event["commitment_id"]
            try:
                item = self._get(db, cid)
                follow = self._follow(db, item, event["source_session_id"])
            except ValueError:
                return False
            return (item["status"] not in {"closed", "dropped"}
                    and follow["enabled"] and follow["revision"] == event["follow_revision"]
                    and self._push_mute(db, cid) == (False, event["mute_revision"])
                    and (event["kind"] != "needs_attention" or
                         (item["status"] == "needs_you" and item["revisit_at"] == float(event["occurrence_key"])))
                    and time.time() - event["created_at"] < self.PUSH_TTL)

    @staticmethod
    def _follow(db, item, source_session_id):
        if item["source_session_id"] != source_session_id:
            raise ValueError("commitment source mismatch")
        commitment_id = item["commitment_id"]
        row = db.execute("SELECT * FROM commitment_follow WHERE commitment_id=? AND source_session_id=?",
                         (commitment_id, source_session_id)).fetchone()
        if row is None:
            return dict(commitment_id=commitment_id, source_session_id=source_session_id,
                        enabled=False, revision=0, updated_at=None)
        return {**dict(row), "enabled": bool(row["enabled"])}

    def get_follow(self, commitment_id, source_session_id):
        with self.connection() as db:
            return self._follow(db, self._get(db, commitment_id), source_session_id)

    def set_follow(self, commitment_id, source_session_id, *, enabled, expected_revision):
        if type(expected_revision) is not int or expected_revision < 0:
            raise ValueError("expected_revision must be a nonnegative integer")
        if type(enabled) is not bool:
            raise ValueError("enabled must be a boolean")
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            item = self._get(db, commitment_id)
            current = self._follow(db, item, source_session_id)
            revision = current["revision"] or 0
            if revision and current["enabled"] == enabled and expected_revision in (revision - 1, revision):
                return current
            if revision != expected_revision:
                raise FollowRevisionConflict("follow revision conflict; refresh before changing consent")
            if enabled and item["status"] in {"closed", "dropped"}:
                raise ValueError("cannot follow a closed or dropped commitment")
            # Revocation leaves a durable fence, even when racing a first opt-in.
            decision = dict(current, enabled=enabled, revision=revision + 1, updated_at=time.time())
            db.execute("""
                INSERT INTO commitment_follow VALUES (:commitment_id, :source_session_id, :enabled, :revision, :updated_at)
                ON CONFLICT(commitment_id) DO UPDATE SET enabled=excluded.enabled,
                    revision=excluded.revision, updated_at=excluded.updated_at
                """, decision)
            return decision
