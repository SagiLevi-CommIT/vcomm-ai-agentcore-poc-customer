"""In-memory conversation session store with TTL-based cleanup.

Thread-safe via ``threading.Lock``, lazy eviction of expired sessions,
configurable TTL from Secrets Manager (``vcomm/app-config`` -> ``session``).
Tenant isolation via composite key ``tenant_id:session_id``.

Ported from Alidade's ``alidade.session.store``.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger("vcomm.session")

DEFAULT_TTL_SECONDS = 1800  # 30 minutes
DEFAULT_MAX_SESSIONS = 500


def _session_cfg() -> dict:
    """Return session config from Secrets Manager (cached by ConfigLoader)."""
    try:
        from vcomm.config import config
        return config.app_config.get("session", {})
    except Exception:
        return {}


@dataclass
class ConversationSession:
    tenant_id: str
    session_id: str
    messages: list = field(default_factory=list)
    created_at: float = field(default_factory=time.time)
    last_accessed: float = field(default_factory=time.time)


class SessionStore:
    """Thread-safe in-memory store for multi-turn conversation history.

    Keys are ``tenant_id:session_id`` to ensure tenant isolation.
    """

    def __init__(self) -> None:
        self._sessions: dict[str, ConversationSession] = {}
        self._lock = threading.Lock()

    def _key(self, tenant_id: str, session_id: str) -> str:
        return f"{tenant_id}:{session_id}"

    def _ttl(self) -> int:
        return int(_session_cfg().get("ttl_seconds", DEFAULT_TTL_SECONDS))

    def _max_sessions(self) -> int:
        return int(_session_cfg().get("max_sessions", DEFAULT_MAX_SESSIONS))

    def get_messages(self, tenant_id: str, session_id: str) -> list[Any] | None:
        """Retrieve conversation messages for a session, or None if expired/missing."""
        with self._lock:
            self._cleanup_expired()
            key = self._key(tenant_id, session_id)
            session = self._sessions.get(key)
            if session is None:
                return None
            session.last_accessed = time.time()
            return session.messages

    def save_messages(self, tenant_id: str, session_id: str, messages: list[Any]) -> None:
        """Save or update conversation messages for a session."""
        with self._lock:
            self._cleanup_expired()
            key = self._key(tenant_id, session_id)
            existing = self._sessions.get(key)
            if existing:
                existing.messages = messages
                existing.last_accessed = time.time()
            else:
                if len(self._sessions) >= self._max_sessions():
                    self._evict_oldest()
                self._sessions[key] = ConversationSession(
                    tenant_id=tenant_id,
                    session_id=session_id,
                    messages=messages,
                )
            logger.debug(
                "Session saved: %s (%d messages, %d active sessions)",
                key,
                len(messages),
                len(self._sessions),
            )

    def _cleanup_expired(self) -> None:
        """Remove sessions older than TTL. Called under lock."""
        now = time.time()
        ttl = self._ttl()
        expired = [
            k
            for k, s in self._sessions.items()
            if now - s.last_accessed > ttl
        ]
        for k in expired:
            del self._sessions[k]
        if expired:
            logger.info(
                "Evicted %d expired sessions (%d remaining)",
                len(expired),
                len(self._sessions),
            )

    def _evict_oldest(self) -> None:
        """Evict the least-recently-accessed session to make room."""
        if not self._sessions:
            return
        oldest_key = min(
            self._sessions,
            key=lambda k: self._sessions[k].last_accessed,
        )
        del self._sessions[oldest_key]
        logger.info("Evicted oldest session %s to stay under limit", oldest_key)


session_store = SessionStore()
