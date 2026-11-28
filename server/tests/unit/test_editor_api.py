"""Editor unlock route: flags, no-store, origin/availability/throttle ordering. No database."""

import ipaddress
import threading

from fastapi import Request
from fastapi.testclient import TestClient

from music_dashboard.app import app
from music_dashboard.editor_auth import COOKIE_NAME, SESSION_SECONDS, EditorAuth

ORIGIN = "https://music.test"
client = TestClient(app, base_url=ORIGIN)
PROXY_PEER = "10.213.77.11"
proxied = TestClient(app, base_url=ORIGIN, client=(PROXY_PEER, 50000))


def login(editor, passphrase=None, **headers):
    return (proxied if "X-Music-Client-IP" in headers else client).post(
        "/api/editor/session",
        json={"passphrase": editor.passphrase if passphrase is None else passphrase},
        headers={"Origin": ORIGIN, **headers},
    )


def test_login_sets_host_only_httponly_secure_cookie(editor):
    res = login(editor)
    assert res.status_code == 200 and res.json() == {"unlocked": True, "expires_in": 3600}
    assert res.headers["cache-control"] == "no-store"
    cookie = res.headers["set-cookie"]
    lowered = cookie.lower()
    assert cookie.startswith(f"{COOKIE_NAME}=")
    for flag in ("httponly", "secure", "samesite=strict", "path=/", f"max-age={SESSION_SECONDS}"):
        assert flag in lowered
    assert "domain" not in lowered
    assert editor.passphrase not in res.text + cookie
    assert editor.auth.valid_session(cookie.split(";")[0].split("=", 1)[1])


def test_wrong_passphrase_sets_no_cookie_and_is_no_store(editor):
    res = login(editor, "wrong passphrase value")
    assert res.status_code == 401 and res.json()["code"] == "invalid_credentials"
    assert "set-cookie" not in res.headers and res.headers["cache-control"] == "no-store"


def test_origin_is_checked_before_throttle_or_hash(editor, monkeypatch):
    monkeypatch.setattr(
        EditorAuth, "verify_passphrase", lambda *_: (_ for _ in ()).throw(AssertionError)
    )
    for _ in range(20):  # foreign origins never consume attempts
        res = client.post(
            "/api/editor/session",
            json={"passphrase": "x"},
            headers={"Origin": "https://evil.test", "X-Forwarded-Host": "music.test"},
        )
        assert res.status_code == 403 and res.json()["code"] == "origin_rejected"
    assert client.post("/api/editor/session", json={"passphrase": "x"}).status_code == 403
    assert editor.auth.throttle._all == type(editor.auth.throttle._all)()


def test_unavailable_when_unconfigured_no_hashing(monkeypatch):
    monkeypatch.setattr(
        EditorAuth, "verify_passphrase", lambda *_: (_ for _ in ()).throw(AssertionError)
    )
    res = client.post("/api/editor/session", json={"passphrase": "x"}, headers={"Origin": ORIGIN})
    assert res.status_code == 503 and res.json()["code"] == "editor_auth_unavailable"


def test_rate_limit_applies_before_hashing(editor, monkeypatch):
    calls = []
    real = EditorAuth.verify_passphrase
    monkeypatch.setattr(
        EditorAuth, "verify_passphrase", lambda self, p: calls.append(1) or real(self, p)
    )
    codes = [login(editor, "wrong passphrase value").status_code for _ in range(10)]
    assert codes[:8] == [401] * 8 and codes[8:] == [429, 429]
    assert len(calls) == 8  # refused attempts never reach Argon2
    limited = login(editor)  # even the right passphrase is refused while limited
    assert limited.status_code == 429 and limited.headers["retry-after"] == "300"
    assert limited.headers["cache-control"] == "no-store" and "set-cookie" not in limited.headers


def test_concurrent_verifications_are_bounded(editor, monkeypatch):
    started, release = threading.Event(), threading.Event()
    inside = []

    def slow(self, passphrase):
        inside.append(1)
        started.set()
        release.wait(5)
        return False

    monkeypatch.setattr(EditorAuth, "verify_passphrase", slow)
    editor.auth.throttle.per_client = 100
    editor.auth.throttle.aggregate = 100
    slots = editor.auth.throttle.concurrency
    results = []
    threads = [
        threading.Thread(target=lambda: results.append(login(editor, "x" * 12).status_code))
        for _ in range(slots)
    ]
    for t in threads:
        t.start()
    while len(inside) < slots:
        started.wait(0.05)
    assert login(editor, "x" * 12).status_code == 429
    release.set()
    for t in threads:
        t.join()
    assert results == [401] * slots
    assert login(editor, "x" * 12).status_code == 401  # slots were released


def test_bad_bodies_are_rejected_without_echo(editor):
    for body in (
        b"not json",
        b"[]",
        b'{"passphrase": 5}',
        b'{"passphrase": ""}',
        b"{" + b" " * 5000,
    ):
        res = client.post(
            "/api/editor/session",
            content=body,
            headers={"Origin": ORIGIN, "Content-Type": "application/json"},
        )
        assert res.status_code == 400 and res.json()["code"] == "invalid_request"
        assert res.headers["cache-control"] == "no-store"
    assert login(editor, "p" * 300).status_code == 400


def test_trusted_header_identity_buckets_clients_separately(editor):
    editor.auth.trusted_peers = (ipaddress.ip_network(PROXY_PEER + "/32"),)
    for _ in range(8):
        assert (
            login(
                editor, "wrong passphrase value", **{"X-Music-Client-IP": "203.0.113.1"}
            ).status_code
            == 401
        )
    assert login(editor, "x" * 12, **{"X-Music-Client-IP": "203.0.113.1"}).status_code == 429
    assert login(editor, "x" * 12, **{"X-Music-Client-IP": "203.0.113.2"}).status_code == 401
    # Garbage identity falls into the shared unknown bucket, never an arbitrary key.
    assert login(editor, "x" * 12, **{"X-Music-Client-IP": "../../etc"}).status_code == 401
    assert set(editor.auth.throttle._clients) == {"203.0.113.1", "203.0.113.2", "unknown"}


def test_header_ignored_unless_peer_is_trusted_proxy(editor):
    editor.auth.trusted_peers = (ipaddress.ip_network("10.213.77.99/32"),)  # not our peer
    for _ in range(8):
        login(editor, "wrong passphrase value", **{"X-Music-Client-IP": "203.0.113.9"})
    assert login(editor, "x" * 12, **{"X-Music-Client-IP": "203.0.113.10"}).status_code == 429


def test_client_identity_peer_matrix():
    auth = EditorAuth(
        "https://m.test", None, b"k", trusted_peers=(ipaddress.ip_network("10.0.0.5/32"),)
    )

    def req(peer, header=None):
        headers = [(b"x-music-client-ip", header.encode())] if header else []
        return Request({"type": "http", "headers": headers, "client": (peer, 1)})

    assert auth.client_identity(req("10.0.0.5", "203.0.113.7")) == "203.0.113.7"
    assert auth.client_identity(req("10.0.0.5")) is None  # trusted peer, no header
    assert auth.client_identity(req("10.0.0.5", "bogus")) is None
    assert auth.client_identity(req("10.0.0.6", "203.0.113.7")) == "10.0.0.6"  # other container
    assert auth.client_identity(Request({"type": "http", "headers": [], "client": None})) is None


def test_mapped_address_and_bad_cidrs_do_not_widen_trust(monkeypatch):
    from music_dashboard.config import settings
    from music_dashboard.editor_auth import load_editor_auth

    monkeypatch.setattr(settings, "editor_auth_dir", None)
    monkeypatch.setattr(settings, "trusted_proxy_peers", "10.0.0.5/24, garbage, 10.0.0.5/32")
    auth = load_editor_auth()
    assert auth.trusted_peers == (ipaddress.ip_network("10.0.0.5/32"),)  # host-bit CIDR dropped

    def req(peer):
        headers = [(b"x-music-client-ip", b"203.0.113.7")]
        return Request({"type": "http", "headers": headers, "client": (peer, 1)})

    assert auth.client_identity(req("::ffff:10.0.0.5")) == "::ffff:10.0.0.5"
    assert auth.client_identity(req("10.0.0.5")) == "203.0.113.7"


def test_untrusted_header_is_ignored(editor):
    for _ in range(8):
        login(editor, "wrong passphrase value", **{"X-Music-Client-IP": "203.0.113.9"})
    assert login(editor, "x" * 12, **{"X-Music-Client-IP": "203.0.113.10"}).status_code == 429
