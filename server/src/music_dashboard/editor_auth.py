"""Shared-passphrase editor unlock: signed session cookie, origin check, login throttling.

Credentials live in two files in MUSIC_EDITOR_AUTH_DIR (mounted read-only into the API only):
an Argon2id hash and an independent random signing key. Both are read once at process start.
Sessions are stateless: ``v1.<expiry>.<mac>`` where the MAC key is derived from the signing key,
the active hash and a per-process startup nonce. Rotating the hash or restarting the API therefore
invalidates every outstanding cookie. Nothing here logs credentials, hashes or cookies.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import ipaddress
import re
import secrets
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from fastapi import Request
from fastapi.responses import JSONResponse

from music_dashboard.config import settings

SESSION_SECONDS = 3600
COOKIE_NAME = "__Host-music_editor"
HASH_FILE = "editor-passphrase.hash"
KEY_FILE = "editor-signing.key"
MIN_KEY_BYTES = 32
MAX_PASSPHRASE_CHARS = 256
MAX_BODY_BYTES = 4096
NO_STORE = {"Cache-Control": "no-store"}


def normalize_origin(value: str | None) -> str | None:
    """Return ``https://host[:port]`` for a bare HTTPS origin, else None."""
    if not value:
        return None
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        return None
    if parts.scheme != "https" or not parts.hostname or parts.username or parts.password:
        return None
    if parts.path or parts.query or parts.fragment or value.endswith(("/", "?", "#")):
        return None
    host = parts.hostname.lower()
    if ":" in host:
        host = f"[{host}]"
    return f"https://{host}" + (f":{port}" if port not in (None, 443) else "")


@dataclass
class LoginThrottle:
    """Pre-hash attempt limits: per client, aggregate, and bounded concurrent verifications."""

    per_client: int = 8
    aggregate: int = 40
    window: float = 300.0
    max_clients: int = 1024
    concurrency: int = 2
    clock: Callable[[], float] = time.monotonic
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _clients: dict[str, deque[float]] = field(default_factory=dict)
    _all: deque[float] = field(default_factory=deque)
    _slots: threading.BoundedSemaphore = field(init=False)

    def __post_init__(self) -> None:
        self._slots = threading.BoundedSemaphore(self.concurrency)

    @staticmethod
    def _trim(entries: deque[float], cutoff: float) -> None:
        while entries and entries[0] <= cutoff:
            entries.popleft()

    def admit(self, identity: str | None) -> bool:
        """Record an attempt before any hashing. Returns False when it must be refused."""
        now = self.clock()
        cutoff = now - self.window
        with self._lock:
            self._trim(self._all, cutoff)
            if len(self._all) >= self.aggregate:
                return False
            for key in [k for k, v in self._clients.items() if not v or v[-1] <= cutoff]:
                del self._clients[key]
            key = identity or "unknown"
            if key not in self._clients and len(self._clients) >= self.max_clients:
                key = "overflow"  # bounded memory: unseen clients share one bucket
            bucket = self._clients.setdefault(key, deque())
            self._trim(bucket, cutoff)
            if len(bucket) >= self.per_client:
                return False
            bucket.append(now)
            self._all.append(now)
            return True

    def try_acquire(self) -> bool:
        return self._slots.acquire(blocking=False)

    def release(self) -> None:
        self._slots.release()


@dataclass
class EditorAuth:
    origin: str | None
    password_hash: str | None
    signing_key: bytes | None
    trusted_peers: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = ()
    nonce: bytes = field(default_factory=lambda: secrets.token_bytes(16))
    throttle: LoginThrottle = field(default_factory=LoginThrottle)
    hasher: PasswordHasher = field(default_factory=PasswordHasher)

    @property
    def available(self) -> bool:
        return bool(self.origin and self.password_hash and self.signing_key)

    def _session_key(self) -> bytes:
        assert self.signing_key is not None and self.password_hash is not None
        material = b"music-editor-session|" + self.password_hash.encode() + b"|" + self.nonce
        return hmac.new(self.signing_key, material, hashlib.sha256).digest()

    def _mac(self, expiry: int) -> str:
        digest = hmac.new(self._session_key(), f"v1.{expiry}".encode(), hashlib.sha256).digest()
        return base64.urlsafe_b64encode(digest).decode().rstrip("=")

    def issue(self, now: float | None = None) -> str:
        expiry = int(time.time() if now is None else now) + SESSION_SECONDS
        return f"v1.{expiry}.{self._mac(expiry)}"

    def valid_session(self, token: str | None, now: float | None = None) -> bool:
        if not self.available or not token or len(token) > 128:
            return False
        parts = token.split(".")
        if len(parts) != 3 or parts[0] != "v1" or not parts[1].isascii() or not parts[1].isdigit():
            return False
        expiry = int(parts[1])
        current = time.time() if now is None else now
        # Server-enforced lifetime: expired or longer-than-policy tokens are never accepted.
        if not current < expiry <= current + SESSION_SECONDS:
            return False
        return hmac.compare_digest(parts[2], self._mac(expiry))

    def verify_passphrase(self, passphrase: str) -> bool:
        assert self.password_hash is not None
        try:
            return self.hasher.verify(self.password_hash, passphrase)
        except (VerifyMismatchError, VerificationError, InvalidHashError):
            return False

    def client_identity(self, request: Request) -> str | None:
        """Client address: X-Music-Client-IP only from a verified immediate proxy peer.

        The TCP peer must be inside MUSIC_TRUSTED_PROXY_PEERS (the web proxy's address); otherwise
        the header is ignored and the peer itself is the identity. A trusted peer with a missing or
        invalid header yields None (one shared "unknown" bucket).
        """
        try:
            peer = ipaddress.ip_address(request.client.host) if request.client else None
        except ValueError:
            peer = None
        if peer is not None and any(peer in net for net in self.trusted_peers):
            raw = request.headers.get("x-music-client-ip", "")
        else:
            raw = str(peer) if peer is not None else ""
        try:
            return str(ipaddress.ip_address(raw.strip()))
        except ValueError:
            return None


_ARGON2ID = re.compile(
    r"^\$argon2id\$v=19\$m=(\d{1,7}),t=(\d{1,3}),p=(\d{1,3})\$([A-Za-z0-9+/]{11,})\$([A-Za-z0-9+/]{22,})$"
)
MAX_MEMORY_KIB = 131072  # two concurrent verifications must fit the API container
MAX_TIME_COST = 10
MAX_PARALLELISM = 16


def _b64_len(value: str) -> int | None:
    try:
        return len(base64.b64decode(value + "=" * (-len(value) % 4), validate=True))
    except (binascii.Error, ValueError):
        return None


def valid_argon2id_hash(candidate: str) -> bool:
    """Strict check of the full PHC string (all six fields) and that its parameters are usable."""
    match = _ARGON2ID.fullmatch(candidate)
    if match is None:
        return False
    memory, time_cost, parallelism = (int(match.group(i)) for i in (1, 2, 3))
    salt_len, hash_len = _b64_len(match.group(4)), _b64_len(match.group(5))
    if salt_len is None or hash_len is None or salt_len < 8 or hash_len < 16:
        return False
    if not (1 <= time_cost <= MAX_TIME_COST and 1 <= parallelism <= MAX_PARALLELISM):
        return False
    if not (8 * parallelism <= memory <= MAX_MEMORY_KIB):
        return False
    try:  # usable: the library must actually run these parameters (mismatch is the expected result)
        PasswordHasher().verify(candidate, "\0 startup self-check")
    except VerifyMismatchError:
        return True
    except (VerificationError, InvalidHashError):
        return False
    return False


MAX_CREDENTIAL_FILE_BYTES = 4096


def _read(path: Path) -> bytes | None:
    try:
        with path.open("rb") as handle:
            data = handle.read(MAX_CREDENTIAL_FILE_BYTES + 1)
        return data if len(data) <= MAX_CREDENTIAL_FILE_BYTES else None
    except OSError:
        return None


def load_editor_auth() -> EditorAuth:
    """Missing, unreadable or malformed settings yield an unavailable (write-disabled) auth."""
    origin = normalize_origin(settings.editor_origin)
    password_hash = signing_key = None
    if settings.editor_auth_dir:
        base = Path(settings.editor_auth_dir)
        raw_hash = _read(base / HASH_FILE)
        raw_key = _read(base / KEY_FILE)
        if raw_hash is not None:
            try:
                candidate = raw_hash.decode("ascii").removesuffix("\n")
            except UnicodeDecodeError:
                candidate = ""
            password_hash = candidate if valid_argon2id_hash(candidate) else None
        if raw_key is not None:
            try:
                decoded = base64.b64decode(raw_key.strip(), validate=True)
            except (binascii.Error, ValueError):
                decoded = b""
            signing_key = decoded if len(decoded) >= MIN_KEY_BYTES else None
    peers = []
    for item in settings.trusted_proxy_peers.split(","):
        try:
            peers.append(ipaddress.ip_network(item.strip())) if item.strip() else None
        except ValueError:
            continue  # invalid or host-bit CIDRs trust nobody (never silently widened)
    return EditorAuth(origin, password_hash, signing_key, trusted_peers=tuple(peers))


@lru_cache(maxsize=1)
def editor_auth() -> EditorAuth:
    return load_editor_auth()


def error(
    status: int, code: str, message: str, headers: dict[str, str] | None = None
) -> JSONResponse:
    return JSONResponse(
        status_code=status,
        content={"code": code, "message": message, "details": []},
        headers={**NO_STORE, **(headers or {})},
    )


def origin_rejected(auth: EditorAuth, request: Request) -> JSONResponse | None:
    """Exact match against the configured external origin; forwarded headers are never used."""
    if auth.origin is None or request.headers.get("origin") == auth.origin:
        return None  # no origin configured: unavailable() reports it
    return error(403, "origin_rejected", "Request origin is not allowed")


def unavailable(auth: EditorAuth) -> JSONResponse | None:
    if auth.available:
        return None
    return error(503, "editor_auth_unavailable", "Editing is not available")


def guard_manual_write(request: Request) -> JSONResponse | None:
    """Gate for manual writes. Runs before any database engine is acquired."""
    auth = editor_auth()
    if (denied := unavailable(auth)) is not None:
        return denied
    if (denied := origin_rejected(auth, request)) is not None:
        return denied
    if not auth.valid_session(request.cookies.get(COOKIE_NAME)):
        return error(401, "auth_required", "Enter the editor passphrase to continue")
    return None
