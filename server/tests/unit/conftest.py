import secrets
from dataclasses import dataclass
from pathlib import Path

import pytest
from argon2 import PasswordHasher

from music_dashboard import editor_auth
from music_dashboard.config import settings
from music_dashboard.presentation import editor_auth_tool

ORIGIN = "https://music.test"


@dataclass
class Editor:
    directory: Path
    passphrase: str  # disposable, generated per test

    @property
    def auth(self) -> editor_auth.EditorAuth:
        return editor_auth.editor_auth()

    def cookie(self) -> dict[str, str]:
        return {"Cookie": f"{editor_auth.COOKIE_NAME}={self.auth.issue()}"}

    @property
    def headers(self) -> dict[str, str]:
        return {"Origin": ORIGIN}


@pytest.fixture
def editor(tmp_path, monkeypatch):
    """Configured editor auth with real files, a cheap hasher and a disposable passphrase."""
    passphrase = secrets.token_urlsafe(18)
    monkeypatch.setattr(editor_auth_tool, "PasswordHasher", lambda: cheap_hasher())
    editor_auth_tool.store(tmp_path, passphrase)
    monkeypatch.setattr(settings, "editor_auth_dir", str(tmp_path))
    monkeypatch.setattr(settings, "editor_origin", ORIGIN)
    monkeypatch.setattr(settings, "trust_client_ip_header", False)
    editor_auth.editor_auth.cache_clear()
    editor_auth.editor_auth().hasher = cheap_hasher()
    yield Editor(tmp_path, passphrase)
    editor_auth.editor_auth.cache_clear()


def cheap_hasher() -> PasswordHasher:
    return PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)


@pytest.fixture(autouse=True)
def _reset_editor_auth():
    editor_auth.editor_auth.cache_clear()
    yield
    editor_auth.editor_auth.cache_clear()
