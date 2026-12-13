"""Owner-profile Portal device registrations, isolated from legacy push broadcast."""

from contextlib import closing, contextmanager
import logging
import os
from pathlib import Path
import re
import sqlite3
import time

logger = logging.getLogger(__name__)
_SCOPE = re.compile(r"[0-9a-f]{64}")
_INSTALLATION = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
_TOKEN = re.compile(r"(?:[0-9a-f]{2}){1,256}")
_TOPIC = re.compile(r"[A-Za-z0-9.-]{1,255}")
_SOURCE = re.compile(r"[A-Za-z0-9_.:-]{1,256}")
_ALERTS = {
    "progress": "A followed commitment was updated.",
    "needs_attention": "A followed commitment needs your attention.",
}


def _matches(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


class StaleRegistration(ValueError):
    """The installation already advanced past this generation."""


def private_registration(rid, params, transport, ok, err, *, remove):
    """Serve the scoped branch only on the authenticated Portal owner transport."""
    home = getattr(transport, "commitment_owner_home", None)
    if home is None:
        return err(rid, 4403, "private push requires an authenticated Portal owner")
    registry = PrivatePushRegistry(home)
    try:
        receipt = {
            "private_commitments": True,
            "registration_generation": params.get("registration_generation"),
        }
        if remove:
            return ok(rid, {**receipt, "removed": registry.unregister(params)})
        from tui_gateway.apns_sender import is_configured

        registry.register(params)
        return ok(
            rid,
            {
                "registered": True,
                **receipt,
                "apns_configured": is_configured(),
                "entry": {},
            },
        )
    except StaleRegistration as exc:
        return err(rid, 4090, str(exc))
    except ValueError as exc:
        return err(rid, 4001, str(exc))
    except (OSError, sqlite3.Error) as exc:
        logger.warning("Private push registry unavailable: %s", type(exc).__name__)
        return err(rid, 5211 if remove else 5210, "private push registry unavailable")


class PrivatePushRegistry:
    """A separate store per server-authenticated owner profile, never by client scope."""

    def __init__(self, home: Path):
        self.path = home / "private_push.sqlite3"

    @contextmanager
    def _connect(self):
        # Create privately before SQLite opens the file (journals inherit its mode).
        fd = os.open(self.path, os.O_CREAT | os.O_WRONLY, 0o600)
        os.close(fd)
        db = sqlite3.connect(self.path)
        db.row_factory = sqlite3.Row
        try:
            with db:
                db.execute("BEGIN IMMEDIATE")
                # Unordered private v1 rows are intentionally never promoted.
                db.execute("""CREATE TABLE IF NOT EXISTS ordered_devices (
                    installation_id TEXT PRIMARY KEY, gateway_scope TEXT NOT NULL,
                    token TEXT NOT NULL UNIQUE, platform TEXT NOT NULL, bundle_id TEXT NOT NULL,
                    bound_at REAL NOT NULL)""")
                db.execute("""CREATE TABLE IF NOT EXISTS registration_fences (
                    installation_id TEXT PRIMARY KEY, generation INTEGER NOT NULL)""")
                yield db
        finally:
            db.close()

    @staticmethod
    def _identity(params):
        installation = params.get("installation_id")
        scope = params.get("gateway_scope")
        generation = params.get("registration_generation")
        if not (
            _matches(_INSTALLATION, installation) and _matches(_SCOPE, scope)
            and type(generation) is int and 0 < generation <= 2**53 - 1
        ):
            raise ValueError("invalid private push registration identity or generation")
        return installation, scope, generation

    @staticmethod
    def _advance(db, installation, generation):
        # Advance even on an absent scoped revocation: a registration could
        # still arrive after a timeout on the client.
        changed = db.execute(
            """INSERT INTO registration_fences VALUES (?, ?)
               ON CONFLICT(installation_id) DO UPDATE SET generation=excluded.generation
               WHERE excluded.generation > registration_fences.generation""",
            (installation, generation),
        ).rowcount
        if changed != 1:
            raise StaleRegistration("stale private push registration generation")

    def register(self, params):
        installation, scope, generation = self._identity(params)
        token = params.get("token")
        if not _matches(_TOKEN, token):
            raise ValueError("invalid private push token")
        platform, topic = params.get("platform"), params.get("bundle_id")
        if platform not in ("ios", "macos") or not _matches(_TOPIC, topic):
            raise ValueError("invalid private push platform or bundle_id")
        try:
            with self._connect() as db:
                self._advance(db, installation, generation)
                if (
                    db.execute("SELECT count(*) FROM ordered_devices").fetchone()[0] >= 50
                    and not db.execute(
                        "SELECT 1 FROM ordered_devices WHERE installation_id=?", (installation,)
                    ).fetchone()
                ):
                    raise ValueError("private push registry is full")
                db.execute(
                    """INSERT INTO ordered_devices VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(installation_id) DO UPDATE SET gateway_scope=excluded.gateway_scope,
                    token=excluded.token, platform=excluded.platform, bundle_id=excluded.bundle_id,
                    bound_at=excluded.bound_at
                    WHERE ordered_devices.gateway_scope != excluded.gateway_scope OR ordered_devices.token != excluded.token
                       OR ordered_devices.platform != excluded.platform OR ordered_devices.bundle_id != excluded.bundle_id""",
                    (installation, scope, token, platform, topic, time.time()),
                )
        except sqlite3.IntegrityError:
            raise ValueError(
                "private push token already bound to an installation"
            ) from None

    def unregister(self, params):
        installation, scope, generation = self._identity(params)
        if params.get("token") is not None:
            raise ValueError("private push revocation is installation and scope based")
        with self._connect() as db:
            self._advance(db, installation, generation)
            return db.execute(
                "DELETE FROM ordered_devices WHERE installation_id=? AND gateway_scope=?",
                (installation, scope),
            ).rowcount == 1

    def recipients(self, *, as_of=None):
        if not self.path.is_file():
            return []
        with self._connect() as db:
            return [
                dict(row)
                for row in db.execute("SELECT * FROM ordered_devices WHERE bound_at <= ? ORDER BY installation_id",
                                      (time.time() if as_of is None else as_of,))
            ]

    def current(self, entry):
        if not self.path.is_file():
            return False
        with self._connect() as db:
            row = db.execute('SELECT * FROM ordered_devices WHERE installation_id=?', (entry['installation_id'],)).fetchone()
            return row is not None and dict(row) == entry


def _private_root(home, source):
    if not _matches(_SOURCE, source) or not (home / 'state.db').is_file():
        return False
    with closing(sqlite3.connect((home / 'state.db').resolve().as_uri() + '?mode=ro', uri=True, timeout=2)) as db:
        row = db.execute('SELECT source, chat_type, parent_session_id FROM sessions WHERE id=?', (source,)).fetchone()
    return bool(row and row[0] in {'desktop', 'gui'} and row[1] in {None, 'dm'} and row[2] is None)


def _payload(entry, source, kind):
    return {
        'aps': {'alert': {'title': 'Portal', 'body': _ALERTS[kind]}},
        'portal_route': 'private_thread_v1',
        'gateway_scope': entry['gateway_scope'],
        'source_session_id': source,
    }


def prepare_commitment_pushes(home: Path, commitment_id: str, source: str, kind: str):
    """Inspect candidate routing only; this does not authorize or deliver an alert."""
    from tui_gateway.commitments import CommitmentStore

    if kind not in _ALERTS or not _private_root(home, source):
        return []
    try:
        if not CommitmentStore(home).get_follow(commitment_id, source)["enabled"]:
            return []
    except ValueError:
        return []
    return [(entry, _payload(entry, source, kind)) for entry in PrivatePushRegistry(home).recipients()]


def _provider_client():
    import httpx
    return httpx.Client(http2=True, trust_env=False)


def deliver_pending(home: Path, *, available=lambda: True):
    """Spend each durable claim once and post only to exact current private bindings."""
    from tui_gateway.apns_sender import _auth_token, _config, _send_one
    from tui_gateway.commitments import CommitmentStore

    registry = PrivatePushRegistry(home)
    cfg = _config()
    if not cfg or not registry.path.is_file() or not (home / 'commitments.sqlite3').is_file():
        return 0
    auth = _auth_token(cfg)
    if auth is None:
        return 0
    store = CommitmentStore(home)
    attempts = 0
    with _provider_client() as client:
        for _ in range(16):
            if not available() or not (event := store.take_pending_push()):
                break
            source, kind = event['source_session_id'], event['kind']
            if kind not in _ALERTS:
                continue
            for entry in registry.recipients(as_of=event['created_at']):
                if not available() or not store.push_current(event) or not _private_root(home, source):
                    break
                if registry.current(entry):
                    _send_one(client, cfg, entry, _payload(entry, source, kind), auth)
                    attempts += 1
    return attempts


def start_private_push_worker(runner, stop):
    """Run one sender for the owned launch profile, independently of inference and cron."""
    from agent.memory_provider import spawn_context_thread
    from gateway.runtime_ownership import process_ownership
    from hermes_constants import get_hermes_home

    home = get_hermes_home().resolve()

    def available():
        return (not stop.is_set() and runner._running and not runner._draining
                and not runner._external_drain_active and process_ownership.owns(home))

    def run():
        from hermes_cli.backend_retirement import retirement
        while not stop.wait(2):
            try:
                if available():
                    with retirement.work() as admitted:
                        if admitted:
                            deliver_pending(home, available=available)
            except Exception as exc:  # health: allow BLE001 -- keep the sender alive; transport errors can expose the device token in the request URL
                logger.warning('Private push worker failed (%s)', type(exc).__name__)

    thread = spawn_context_thread(run, name='gateway-private-push')
    process_ownership.start_writer(thread)
    return thread
