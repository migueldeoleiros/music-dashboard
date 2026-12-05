from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """API settings deliberately have no music-service credential fields."""

    model_config = SettingsConfigDict(env_prefix="MUSIC_", extra="ignore")
    database_url: str = "postgresql+psycopg://music_api@db/music_dashboard"
    fixture_mode: bool = True
    # Public per-listen feeds are separately opt-in; fixture mode always fails closed.
    public_event_feeds_enabled: bool = False
    # Manual-refresh unlock. Both unset/invalid => manual writes are disabled (fail closed).
    editor_auth_dir: str | None = None  # read-only dir with the Argon2id hash and signing key
    editor_origin: str | None = None  # explicit external origin, e.g. https://music.example
    # Comma-separated CIDRs of the immediate proxy peer(s). X-Music-Client-IP is honoured only when
    # the TCP peer is inside; empty = trust nobody (the peer address is the client identity).
    trusted_proxy_peers: str = ""
    # Song/album merge routes answer from contracts/fixtures (frontend integration only).
    item_merge_fixtures: bool = False
    # Serve statistics from published stats_* snapshots (legacy reader when off / none published).
    stats_snapshots: bool = False


settings = Settings()


def refresh_enabled() -> bool:
    """Refresh needs a live database, so fixture mode disables it."""
    return not settings.fixture_mode
