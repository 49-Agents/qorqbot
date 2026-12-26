import base64
import json
import os
import uuid
from contextlib import contextmanager
from pathlib import Path

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .models import compact, digest_of
from .store import database, now

SCHEMA = """
CREATE TABLE IF NOT EXISTS private_history_binding (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1), account_id TEXT NOT NULL, start_cursor TEXT NOT NULL,
    key_id TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS events (event_id TEXT PRIMARY KEY, digest TEXT NOT NULL, envelope TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS collection (singleton INTEGER PRIMARY KEY CHECK(singleton=1), cursor TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS observed_messages (id TEXT PRIMARY KEY, digest TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS observed_metadata (id TEXT PRIMARY KEY, digest TEXT NOT NULL);
"""
EXTERNAL_SCHEMA = """
CREATE TABLE IF NOT EXISTS external_history_bindings (
    provider TEXT NOT NULL, account_address TEXT NOT NULL, start_at TEXT NOT NULL, PRIMARY KEY(provider,account_address));
CREATE TABLE IF NOT EXISTS external_history_observations (identity TEXT PRIMARY KEY, digest TEXT NOT NULL);
"""


class PrivateHistory:
    def __init__(self, config, account_id, operational_database):
        self.config, self.account_id = config, account_id
        self.path = Path(config.database).expanduser()
        if not self.path.is_absolute() or self.path.resolve() == operational_database.resolve():
            raise ValueError("Use a separate absolute private history database")
        if any(path.is_symlink() for path in (self.path, *self.path.parents)):
            raise ValueError("History path cannot contain symlinks")
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.public_key = serialization.load_pem_public_key(Path(config.public_key_file).read_bytes())
        if not isinstance(self.public_key, rsa.RSAPublicKey) or self.public_key.key_size < 2048:
            raise ValueError("History requires an RSA public key of at least 2048 bits")
        self.key_id = digest_of(self.public_key.public_bytes(serialization.Encoding.DER,
            serialization.PublicFormat.SubjectPublicKeyInfo))
        with self.connect() as db:
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if tables and "private_history_binding" not in tables:
                raise ValueError("Refusing to adopt unrelated history database")
            db.executescript(SCHEMA)
            binding = (1, account_id, config.start_cursor, self.key_id)
            db.execute("INSERT OR IGNORE INTO private_history_binding VALUES(?,?,?,?)", binding)
            if tuple(db.execute("SELECT * FROM private_history_binding").fetchone()) != binding:
                raise ValueError("Private history account, starting cursor, and encryption key cannot be reassigned")
            db.execute("INSERT OR IGNORE INTO collection VALUES(1,?)", (config.start_cursor,))
        os.chmod(self.path, 0o600)

    def connect(self):
        return database(self.path)

    @contextmanager
    def _writing(self):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    def seal(self, event_id, kind, content):
        """The (event_id, digest, envelope) record; only the owner's private key opens the envelope."""
        payload = compact({"event_id": event_id, "kind": kind, "content": content}, allow_nan=False).encode()
        digest = digest_of(payload)
        key, nonce = AESGCM.generate_key(bit_length=256), os.urandom(12)
        ciphertext = AESGCM(key).encrypt(nonce, payload, f"{self.key_id}:{event_id}:{digest}".encode())
        wrapped = self.public_key.encrypt(key, padding.OAEP(padding.MGF1(hashes.SHA256()), hashes.SHA256(), None))
        return event_id, digest, json.dumps({"version": 1, "key_id": self.key_id, "algorithm": "RSA-OAEP-SHA256+A256GCM",
            **{name: base64.b64encode(value).decode() for name, value in
                (("wrapped_key", wrapped), ("nonce", nonce), ("ciphertext", ciphertext))}})

    def append_sealed(self, record):
        with self._writing() as db:
            self._append(db, record)

    @staticmethod
    def _append(db, record):
        prior = db.execute("SELECT digest FROM events WHERE event_id=?", record[:1]).fetchone()
        if prior and prior[0] != record[1]:
            raise ValueError("History event ID belongs to different content")
        db.execute("INSERT OR IGNORE INTO events VALUES(?,?,?)", record)

    def append(self, event_id, kind, content):
        self.append_sealed(self.seal(event_id, kind, content))
        return {"event_id": event_id, "stored": True}

    def cursor(self):
        with self.connect() as db:
            return db.execute("SELECT cursor FROM collection").fetchone()[0]

    def advance(self, cursor):
        with self.connect() as db:
            db.execute("UPDATE collection SET cursor=?", (cursor,))

    def observed(self, identity):
        with self.connect() as db:
            return db.execute("SELECT 1 FROM observed_messages WHERE id=?", (identity,)).fetchone() is not None

    @staticmethod
    def _origin(provider, **account):
        return {"schema_version": 1, "provider": provider, "observed_at": now(), **account}

    def _fastmail(self):
        return self._origin("fastmail-jmap", account_id=self.account_id)

    def _external(self, provider, account_address):
        """What every event of a bound source carries."""
        if self.external_binding(provider, account_address) is None:
            raise ValueError("External history requires an explicit bound cutover")
        return self._origin(provider, account_address=account_address, capture_scope="account")

    def _observe(self, table, column, identity, snapshot, prefix, kind, content):
        """Appends an event only when the snapshot differs from the last one kept for this identity."""
        digest = digest_of(compact(snapshot, allow_nan=False))
        with self._writing() as db:
            prior = db.execute(f"SELECT digest FROM {table} WHERE {column}=?", (identity,)).fetchone()
            if prior is None or prior[0] != digest:
                self._append(db, self.seal(prefix + str(uuid.uuid4()), kind, content))
                db.execute(f"INSERT OR REPLACE INTO {table} VALUES(?,?)", (identity, digest))

    def observation(self, identity, snapshot, *, provenance=None):
        self._observe("observed_messages", "id", identity, snapshot, "provider:", "provider.message",
            {**self._fastmail(), "message": snapshot, "provenance": provenance or {}})

    def metadata_observation(self, kind, snapshot, *, provenance=None):
        self._observe("observed_metadata", "id", kind, snapshot, "provider:", kind,
            {**self._fastmail(), **snapshot, "provenance": provenance or {}})

    def _gap(self, event_id, content):
        with self._writing() as db:
            if not db.execute("SELECT 1 FROM events WHERE event_id=?", (event_id,)).fetchone():
                self._append(db, self.seal(event_id, "provider.collection_gap", content))

    def collection_gap(self, error, status=None, *, message_id=None):
        cursor = self.cursor()
        message = {} if message_id is None else {"message_id": message_id}
        identity = ":".join([cursor, error, str(status), *message.values()])
        self._gap("collection-gap:" + digest_of(identity), {**self._fastmail(), "cursor": cursor, "error": error,
            "provider_status": status, **message, "capture_scope": self.config.capture_scope})

    def external_binding(self, provider, account_address, start_at=None):
        """The start bound before this call, or None; start_at binds one."""
        if provider != "outlook-web":
            raise ValueError("Unsupported external history provider")
        with self.connect() as db:
            db.executescript(EXTERNAL_SCHEMA)
            prior = db.execute("SELECT start_at FROM external_history_bindings WHERE provider=? AND account_address=?",
                (provider, account_address)).fetchone()
            if start_at is not None:
                if prior and prior[0] != start_at:
                    raise ValueError("External history account cutover cannot be reassigned")
                db.execute("INSERT OR IGNORE INTO external_history_bindings VALUES(?,?,?)", (provider, account_address, start_at))
            return prior[0] if prior else None

    def external_observation(self, provider, account_address, identity, snapshot, *, kind="provider.message", provenance=None):
        origin = self._external(provider, account_address)
        self._observe("external_history_observations", "identity",
            compact([provider, account_address, kind, identity]), snapshot, "external-provider:", kind,
            {**origin, "provenance": provenance or {},
                "message" if kind == "provider.message" else "snapshot": snapshot})

    def external_gap(self, provider, account_address, cursor, error, *, status=None, message_id=None):
        origin = self._external(provider, account_address)
        identity = compact([provider, account_address, cursor, error, status, message_id])
        self._gap("external-gap:" + digest_of(identity), {**origin, "cursor": cursor, "error": error,
            "provider_status": status, "message_id": message_id})
