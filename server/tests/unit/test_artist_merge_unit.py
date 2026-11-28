# ruff: noqa: E501
"""Pure-logic tests: preview token, DB error mapping, DTO strictness, search query rules."""

import time
import uuid
from types import SimpleNamespace

import pytest
from pydantic import ValidationError
from sqlalchemy.exc import DBAPIError

from music_dashboard.application import artist_merge as am
from music_dashboard.application.identity_search import escape_like, normalize_query
from music_dashboard.presentation.api.schemas.merge import MergeCommitRequest

KEY = am.derive_token_key(b"k" * 32)
S, T = "name:a", "056e4f3e-d505-4dad-8ec1-d04f521cbb56"


def tok(exp=None, s=S, t=T, v="3", key=KEY):
    return am.sign_preview_token(key, s, t, v, exp or int(time.time()) + 60)


def test_token_roundtrip_and_bindings():
    assert am.verify_preview_token(KEY, tok(), S, T, "3")
    assert not am.verify_preview_token(KEY, tok(), S, T, "4")
    assert not am.verify_preview_token(KEY, tok(), "name:b", T, "3")
    assert not am.verify_preview_token(KEY, tok(), S, "name:b", "3")
    assert not am.verify_preview_token(KEY, tok(exp=int(time.time()) - 1), S, T, "3")
    assert not am.verify_preview_token(am.derive_token_key(b"z" * 32), tok(), S, T, "3")


@pytest.mark.parametrize("bad", ["", "x", "a.b", "a.b.c", "." * 3, "é.é", "A" * 5000])
def test_token_garbage_never_raises(bad):
    assert not am.verify_preview_token(KEY, bad, S, T, "3")


def test_token_tamper():
    t = tok()
    payload, mac = t.split(".")
    assert not am.verify_preview_token(KEY, payload + "." + mac[:-2] + "AA", S, T, "3")
    assert not am.verify_preview_token(KEY, "A" + payload[1:] + "." + mac, S, T, "3")


def test_token_key_is_domain_separated():
    assert am.derive_token_key(b"k" * 32) != b"k" * 32
    assert len(am.derive_token_key(b"k" * 32)) == 32


def dbapi(sqlstate, message):
    orig = SimpleNamespace(
        sqlstate=sqlstate, diag=SimpleNamespace(message_primary=message, message_detail="root")
    )
    return DBAPIError("stmt", {}, orig)


def test_map_db_error():
    r = am.map_db_error(dbapi("MD409", "stale_preview"))
    assert isinstance(r, am.MergeFailure) and r.code == "stale_preview"
    r = am.map_db_error(dbapi("MD409", "source_not_canonical"))
    assert r.details == ["root"]
    assert am.map_db_error(dbapi("55P03", "canceling statement due to lock timeout")) == "busy"
    assert am.map_db_error(dbapi("57014", "x")) == "unavailable"
    assert am.map_db_error(dbapi("MD409", "weird_new_code")) == "unavailable"


def valid(**kw):
    return {
        "source_key": S,
        "target_key": T,
        "preview_token": "a.b",
        "mapping_version": "0",
        "idempotency_key": str(uuid.uuid4()),
        **kw,
    }


def test_commit_request_strict():
    m = MergeCommitRequest(**valid())
    assert (m.display_name_from, m.display_image_from) == ("target", "target")
    for bad in (
        {"extra": 1},
        {"mapping_version": "01x"},
        {"mapping_version": "1" * 19},
        {"idempotency_key": "nope"},
        {"preview_token": "x" * 2049},
        {"display_image_from": "none"},
    ):
        with pytest.raises(ValidationError):
            MergeCommitRequest(**valid(**bad))


def test_query_normalisation_and_like_escape():
    assert normalize_query("  Daft  ") == "Daft"
    assert normalize_query("ab") == "ab" and normalize_query("a") is None
    assert normalize_query("x" * 100) and normalize_query("x" * 101) is None
    assert normalize_query("a\x00b") is None and normalize_query("a\x7fb") is None
    assert escape_like("50%_\\") == "50\\%\\_\\\\"
