import base64
import os
import stat

import pytest

from music_dashboard import editor_auth
from music_dashboard.config import settings
from music_dashboard.editor_auth import (
    HASH_FILE,
    KEY_FILE,
    SESSION_SECONDS,
    EditorAuth,
    LoginThrottle,
    load_editor_auth,
    normalize_origin,
)
from music_dashboard.presentation import editor_auth_tool


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("https://Music.Example", "https://music.example"),
        ("https://music.example:443", "https://music.example"),
        ("https://music.example:8443", "https://music.example:8443"),
        ("https://[::1]:8443", "https://[::1]:8443"),
        ("http://music.example", None),
        ("https://music.example/", None),
        ("https://music.example/x", None),
        ("https://user@music.example", None),
        ("https://music.example?x", None),
        ("music.example", None),
        ("", None),
        (None, None),
    ],
)
def test_origin_normalization(value, expected):
    assert normalize_origin(value) == expected


def configure(monkeypatch, directory, origin="https://music.test"):
    monkeypatch.setattr(settings, "editor_auth_dir", str(directory) if directory else None)
    monkeypatch.setattr(settings, "editor_origin", origin)
    return load_editor_auth()


def test_missing_or_invalid_settings_disable(editor, tmp_path, monkeypatch):
    assert configure(monkeypatch, editor.directory).available
    assert not configure(monkeypatch, None).available
    assert not configure(monkeypatch, tmp_path / "missing").available
    assert not configure(monkeypatch, editor.directory, origin=None).available
    assert not configure(monkeypatch, editor.directory, origin="http://music.test").available
    (editor.directory / KEY_FILE).chmod(0o600)
    (editor.directory / KEY_FILE).write_text(base64.b64encode(b"short").decode())
    assert not configure(monkeypatch, editor.directory).available
    (editor.directory / KEY_FILE).write_text("!!not base64!!")
    assert not configure(monkeypatch, editor.directory).available


def test_non_argon2id_hash_is_rejected(editor, monkeypatch):
    (editor.directory / HASH_FILE).chmod(0o600)
    (editor.directory / HASH_FILE).write_text("$2b$12$notargon")
    assert not configure(monkeypatch, editor.directory).available


def test_session_expiry_tamper_and_lifetime(editor):
    auth = editor.auth
    now = 1_000_000.0
    token = auth.issue(now)
    assert auth.valid_session(token, now + SESSION_SECONDS - 1)
    assert not auth.valid_session(token, now + SESSION_SECONDS)  # server-enforced expiry
    assert not auth.valid_session(token, now - 10_000)  # lifetime beyond policy
    version, expiry, mac = token.split(".")
    assert not auth.valid_session(f"{version}.{int(expiry) + 1}.{mac}", now)
    assert not auth.valid_session(f"{version}.{expiry}.{mac[:-2]}AA", now)
    for junk in (None, "", "v1", "v2.1.2", "v1.-1.x", "v1.１２.x", "x" * 500):
        assert not auth.valid_session(junk, now)


def test_restart_and_rotation_invalidate_sessions(editor, monkeypatch):
    first = editor.auth
    token = first.issue()
    restarted = load_editor_auth()  # new startup nonce, same files
    assert restarted.nonce != first.nonce and not restarted.valid_session(token)
    same_files = EditorAuth(first.origin, first.password_hash, first.signing_key, nonce=first.nonce)
    assert same_files.valid_session(token)
    monkeypatch.setattr(editor_auth_tool, "PasswordHasher", lambda: first.hasher)
    editor_auth_tool.store(editor.directory, "another disposable phrase")  # rotation
    rotated = EditorAuth(**{**vars(load_editor_auth()), "nonce": first.nonce})
    assert rotated.available and not rotated.valid_session(token)


def test_stored_files_are_private_and_independent(editor):
    mode = lambda name: stat.S_IMODE(os.stat(editor.directory / name).st_mode)  # noqa: E731
    assert mode(HASH_FILE) == mode(KEY_FILE) == 0o400
    text = (editor.directory / HASH_FILE).read_text()
    assert text.startswith("$argon2id$") and editor.passphrase not in text
    key = (editor.directory / KEY_FILE).read_text()
    assert editor.passphrase not in key and len(base64.b64decode(key)) == 32
    assert not list(editor.directory.glob(".*.tmp"))


def test_rotation_replaces_key_and_hash(editor, monkeypatch):
    before = [(editor.directory / n).read_text() for n in (HASH_FILE, KEY_FILE)]
    monkeypatch.setattr(editor_auth_tool, "PasswordHasher", lambda: editor.auth.hasher)
    editor_auth_tool.store(editor.directory, "a brand new passphrase")
    after = [(editor.directory / n).read_text() for n in (HASH_FILE, KEY_FILE)]
    assert before[0] != after[0] and before[1] != after[1]
    assert load_editor_auth().verify_passphrase("a brand new passphrase")
    assert not load_editor_auth().verify_passphrase(editor.passphrase)


def test_tool_prompts_without_args_and_validates(tmp_path, monkeypatch, capsys):
    answers = iter(["short", "short"])
    monkeypatch.setattr("getpass.getpass", lambda prompt: next(answers))
    assert editor_auth_tool.main(["setup", "--dir", str(tmp_path)]) == 1
    assert not (tmp_path / HASH_FILE).exists()
    answers = iter(["long enough phrase", "different phrase!!"])
    assert editor_auth_tool.main(["setup", "--dir", str(tmp_path)]) == 1
    assert editor_auth_tool.main(["rotate", "--dir", str(tmp_path)]) == 1  # not configured
    answers = iter(["long enough phrase"] * 2)
    assert editor_auth_tool.main(["setup", "--dir", str(tmp_path)]) == 0
    assert editor_auth_tool.main(["setup", "--dir", str(tmp_path)]) == 1  # already configured
    out = capsys.readouterr()
    assert "long enough phrase" not in out.out + out.err


def test_throttle_aggregate_overflow_and_expiry():
    now = [0.0]
    t = LoginThrottle(per_client=2, aggregate=5, window=10, max_clients=2, clock=lambda: now[0])
    assert t.admit("a") and t.admit("a") and not t.admit("a")
    assert t.admit("b")
    t = LoginThrottle(per_client=2, aggregate=5, window=10, max_clients=2, clock=lambda: now[0])
    assert t.admit("a") and t.admit("b")
    assert t.admit("c") and t.admit("d")  # c, d share the overflow bucket (2 per window)
    assert not t.admit("e")  # overflow bucket full
    assert len(t._clients) == 3
    now[0] = 11.0
    assert t.admit("e") and len(t._clients) == 1  # old entries pruned
    agg = LoginThrottle(per_client=99, aggregate=3, window=10, clock=lambda: now[0])
    assert [agg.admit(f"c{i}") for i in range(5)] == [True] * 3 + [False] * 2
    assert agg.admit(None) is False


def test_concurrency_slots():
    t = LoginThrottle(concurrency=2)
    assert t.try_acquire() and t.try_acquire() and not t.try_acquire()
    t.release()
    assert t.try_acquire()


def test_module_cache_reload(editor, monkeypatch):
    first = editor_auth.editor_auth()
    assert editor_auth.editor_auth() is first
    editor_auth.editor_auth.cache_clear()
    assert editor_auth.editor_auth() is not first


def test_scheduled_worker_admission_does_not_depend_on_editor_auth():
    from pathlib import Path

    root = Path(editor_auth.__file__).parent
    offenders = [
        p.name
        for p in root.rglob("*.py")
        if "editor_auth" in p.read_text()
        and p.name
        not in {
            "editor_auth.py",
            "editor_auth_tool.py",
            "refresh.py",
            "editor.py",
            "merge.py",  # preview/commit routes reuse the editor guard
            "merge_items.py",  # song/album commit reuses the editor guard
            "config.py",
            "app.py",
        }
    ]
    assert offenders == []


GOOD = "$argon2id$v=19$m=8,t=1,p=1$c29tZXNhbHRzYWx0$aGFzaGhhc2hoYXNoaGFzaA"


@pytest.mark.parametrize(
    "stored",
    [
        "$argon2id$garbage",
        "$argon2id$v=19$m=8,t=1,p=1$c29tZXNhbHRzYWx0",  # five fields: no hash
        "$argon2id$v=19$m=8,t=1,p=1$$aGFzaGhhc2hoYXNoaGFzaA",  # empty salt
        "$argon2id$v=19$m=8,t=1,p=1$c29tZXNhbHRzYWx0$",  # empty hash
        "$argon2id$v=19$m=8,t=1,p=1$c29tZXNhbHRzYWx0$aGFzaGhhc2hoYXNoaGFzaA$extra",
        "$argon2i$v=19$m=8,t=1,p=1$c29tZXNhbHRzYWx0$aGFzaGhhc2hoYXNoaGFzaA",  # wrong variant
        "$argon2id$v=16$m=8,t=1,p=1$c29tZXNhbHRzYWx0$aGFzaGhhc2hoYXNoaGFzaA",  # old version
        "$argon2id$v=19$m=0,t=1,p=1$c29tZXNhbHRzYWx0$aGFzaGhhc2hoYXNoaGFzaA",  # zero memory
        "$argon2id$v=19$m=8,t=0,p=1$c29tZXNhbHRzYWx0$aGFzaGhhc2hoYXNoaGFzaA",  # zero time
        "$argon2id$v=19$m=8,t=1,p=0$c29tZXNhbHRzYWx0$aGFzaGhhc2hoYXNoaGFzaA",  # zero lanes
        "$argon2id$v=19$m=4,t=1,p=1$c29tZXNhbHRzYWx0$aGFzaGhhc2hoYXNoaGFzaA",  # m < 8p
        "$argon2id$v=19$m=999999,t=1,p=1$c29tZXNhbHRzYWx0$aGFzaGhhc2hoYXNoaGFzaA",  # DoS memory
        "$argon2id$v=19$m=8,t=99,p=1$c29tZXNhbHRzYWx0$aGFzaGhhc2hoYXNoaGFzaA",  # DoS time
        "$argon2id$v=19$m=8,t=1,p=99$c29tZXNhbHRzYWx0$aGFzaGhhc2hoYXNoaGFzaA",  # too many lanes
        "$argon2id$v=19$m=8,t=1,p=1$c2hvcnQ$aGFzaGhhc2hoYXNoaGFzaA",  # salt < 8 bytes
        "$argon2id$v=19$m=8,t=1,p=1$c29tZXNhbHRzYWx0$c2hvcnQ",  # hash < 16 bytes
        "$argon2id$v=19$m=8,t=1,p=1$c29t!XNhbHRzYWx0$aGFzaGhhc2hoYXNoaGFzaA",  # bad base64
        "$argon2id$v=19$m=8,t=1,p=1$c29tZXNhbHRzYWx0$aGFzaGhhc2hoYXNoaGFzaA==",  # padding
        "$argon2id$v=19$m=8,t=1,p=1$c29tZXNhbHRzYWx0$aGFzaGhhc2hoYXNoaGFzaA\n\n",  # trailing data
        " $argon2id$v=19$m=8,t=1,p=1$c29tZXNhbHRzYWx0$aGFzaGhhc2hoYXNoaGFzaA",  # leading space
        "$argon2id$v=19$m=8,t=1,p=1$c29tZXNhbHRzYWx0$aGFzaGhhc2hoYXNoaGFzaA\u00e9",  # unicode
        "$argon2id$v=19$m=8,t=1,p=1$c29tZXNhbHRzYWx0$" + "A" * 5000,  # oversize file
    ],
)
def test_malformed_argon2_hash_is_unavailable(editor, monkeypatch, stored):
    (editor.directory / HASH_FILE).chmod(0o600)
    (editor.directory / HASH_FILE).write_text(stored)
    assert not configure(monkeypatch, editor.directory).available


def test_well_formed_argon2_hash_is_accepted(editor, monkeypatch):
    (editor.directory / HASH_FILE).chmod(0o600)
    (editor.directory / HASH_FILE).write_text(GOOD + "\n")
    assert configure(monkeypatch, editor.directory).available


def test_unavailable_auth_answers_503_on_both_routes(editor, monkeypatch):
    from fastapi.testclient import TestClient

    from music_dashboard.app import app

    (editor.directory / HASH_FILE).chmod(0o600)
    (editor.directory / HASH_FILE).write_text("$argon2id$v=19$m=8,t=1,p=1$c29tZXNhbHRzYWx0$x$extra")
    monkeypatch.setattr(settings, "editor_auth_dir", str(editor.directory))
    monkeypatch.setattr(settings, "editor_origin", "https://music.test")
    monkeypatch.setattr(settings, "fixture_mode", False)
    editor_auth.editor_auth.cache_clear()
    web = TestClient(app, base_url="https://music.test")
    for path, body in (("/api/editor/session", {"passphrase": "x"}), ("/api/refresh", None)):
        res = web.post(path, json=body, headers={"Origin": "https://music.test"})
        assert res.status_code == 503 and res.json()["code"] == "editor_auth_unavailable"
        assert res.headers["cache-control"] == "no-store"
