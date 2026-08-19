"""Content-addressed cache for AI transforms.

Keyed on ``sha256(code) + source_version + target_version + rule + provider +
model``. The spec asks for the first three; the last three are included because
they change the answer. Serving a Claude transform after the operator switched
to Nemotron -- or reusing a v17 answer for a v19 hop -- would silently
misattribute an audited change.

Backed by its own SQLite file rather than the job database: the cache is
disposable, and deleting it must never risk a job's audit trail.
"""

from __future__ import annotations

import hashlib
import sqlite3
import threading
from dataclasses import dataclass
from pathlib import Path

from app.ai.parsing import TransformReply

_SCHEMA = """
CREATE TABLE IF NOT EXISTS transform_cache (
    key           TEXT PRIMARY KEY,
    new_code      TEXT NOT NULL,
    rationale     TEXT NOT NULL,
    provider      TEXT NOT NULL,
    model         TEXT NOT NULL,
    input_tokens  INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    created_at    TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
"""


def code_hash(code: str) -> str:
    """SHA-256 of a code span, as recorded on every :class:`~app.models.Change`."""
    return hashlib.sha256(code.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class CacheKey:
    """Everything that makes one transform distinct from another."""

    code_sha: str
    source_version: str
    target_version: str
    rule_id: str
    provider: str
    model: str

    def digest(self) -> str:
        """A stable single-string key.

        Hashed rather than concatenated so that a model name containing the
        separator cannot collide with a different key.
        """
        joined = "\x1f".join(
            (
                self.code_sha,
                self.source_version,
                self.target_version,
                self.rule_id,
                self.provider,
                self.model,
            )
        )
        return hashlib.sha256(joined.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class CachedTransform:
    """A cache hit."""

    reply: TransformReply
    provider: str
    model: str


class TransformCache:
    """SQLite-backed store for model answers.

    Every method swallows storage errors: a broken cache must degrade into a
    cache miss, never into a failed migration.
    """

    def __init__(self, path: Path, *, enabled: bool = True) -> None:
        self._path = path
        self._enabled = enabled
        #: One connection guarded by a lock. The pipeline runs on a worker
        #: thread while the cache may be touched from another, and SQLite
        #: connections are not shareable across threads by default.
        self._lock = threading.Lock()
        self._connection: sqlite3.Connection | None = None

    def _connect(self) -> sqlite3.Connection | None:
        if not self._enabled:
            return None
        if self._connection is not None:
            return self._connection
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            connection = sqlite3.connect(
                self._path, check_same_thread=False, timeout=5.0
            )
            connection.executescript(_SCHEMA)
            connection.commit()
        except Exception:
            self._enabled = False
            return None
        self._connection = connection
        return connection

    def get(self, key: CacheKey) -> CachedTransform | None:
        """Return the stored answer for ``key``, or ``None``."""
        with self._lock:
            connection = self._connect()
            if connection is None:
                return None
            try:
                row = connection.execute(
                    "SELECT new_code, rationale, provider, model "
                    "FROM transform_cache WHERE key = ?",
                    (key.digest(),),
                ).fetchone()
            except Exception:
                return None
        if row is None:
            return None
        return CachedTransform(
            reply=TransformReply(new_code=row[0], rationale=row[1]),
            provider=row[2],
            model=row[3],
        )

    def put(
        self,
        key: CacheKey,
        reply: TransformReply,
        *,
        input_tokens: int = 0,
        output_tokens: int = 0,
    ) -> None:
        """Store ``reply`` under ``key``, replacing any previous entry."""
        with self._lock:
            connection = self._connect()
            if connection is None:
                return
            try:
                connection.execute(
                    "INSERT OR REPLACE INTO transform_cache "
                    "(key, new_code, rationale, provider, model, input_tokens, "
                    " output_tokens) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        key.digest(),
                        reply.new_code,
                        reply.rationale,
                        key.provider,
                        key.model,
                        input_tokens,
                        output_tokens,
                    ),
                )
                connection.commit()
            except Exception:
                return

    def close(self) -> None:
        """Release the connection."""
        with self._lock:
            if self._connection is not None:
                try:
                    self._connection.close()
                finally:
                    self._connection = None
