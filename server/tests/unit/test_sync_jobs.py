"""Registry scheduling and credential-safe CLI errors; no network or database calls."""

import argparse
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pytest
from test_sync_application import MemoryRepository

from music_dashboard.application.jobs import sync as job
from music_dashboard.application.sync_listens import SyncBusy
from music_dashboard.presentation.cli_commands import sync as cli


@pytest.fixture
def runtime(monkeypatch):
    from music_dashboard.infrastructure.listenbrainz import listens, transport
    from music_dashboard.infrastructure.persistence import database
    from music_dashboard.infrastructure.persistence.repositories import listening_sync

    monkeypatch.setenv("MUSIC_FIXTURE_MODE", "false")
    monkeypatch.delenv("MUSIC_RECONCILE_INTERVAL_SECONDS", raising=False)
    monkeypatch.setenv("LISTENBRAINZ_USERNAME", "synthetic-user")
    monkeypatch.setenv("LISTENBRAINZ_TOKEN", "synthetic-test-token")
    repo = MemoryRepository()
    now = datetime.now(UTC)
    repo.state = {"last_export_at": now, "last_incremental_at": now}
    engine = Mock()
    monkeypatch.setattr(database, "create_db_engine", lambda: engine)
    monkeypatch.setattr(listening_sync, "SyncRepository", lambda engine: repo)
    monkeypatch.setattr(listens, "ListenBrainzClient", lambda transport, **kw: Mock())
    monkeypatch.setattr(transport, "UrllibHttpTransport", Mock())
    incremental, reconcile = (
        Mock(return_value={"mode": "incremental"}),
        Mock(return_value={"mode": "reconcile"}),
    )
    monkeypatch.setattr(job, "sync_listens", incremental)
    monkeypatch.setattr(job, "reconcile_history", reconcile)
    return repo, engine, incremental, reconcile


def test_not_due_does_not_dispatch(runtime):
    repo, engine, incremental, reconcile = runtime
    assert job.run_sync("incremental", scheduled=True) == {"status": "not-due"}
    incremental.assert_not_called()
    reconcile.assert_not_called()
    engine.dispose.assert_called_once()


def test_stale_incremental_never_scheduled_by_sync_tick(runtime):
    repo, engine, incremental, reconcile = runtime
    repo.state["last_incremental_at"] -= timedelta(days=3)
    assert job.run_sync("incremental", scheduled=True) == {"status": "not-due"}
    incremental.assert_not_called()
    reconcile.assert_not_called()


@pytest.mark.parametrize("interval", [None, "0"])
def test_periodic_export_is_disabled_without_opt_in(runtime, monkeypatch, interval):
    repo, engine, incremental, reconcile = runtime
    if interval is not None:
        monkeypatch.setenv("MUSIC_RECONCILE_INTERVAL_SECONDS", interval)
    repo.state["last_export_at"] -= timedelta(days=365)
    assert job.run_sync("reconcile", scheduled=True) == {"status": "not-due"}
    incremental.assert_not_called()
    reconcile.assert_not_called()


def test_explicit_reconcile_works_without_periodic_exports(runtime):
    _, _, incremental, reconcile = runtime
    assert job.run_sync("reconcile") == {"mode": "reconcile"}
    reconcile.assert_called_once()
    incremental.assert_not_called()


@pytest.mark.parametrize("state", ["weekly", "bootstrap", "ambiguous"])
def test_opt_in_weekly_bootstrap_and_ambiguity_use_exports(runtime, monkeypatch, state):
    repo, engine, incremental, reconcile = runtime
    if state == "weekly":
        monkeypatch.setenv("MUSIC_RECONCILE_INTERVAL_SECONDS", "604800")
        repo.state["last_export_at"] -= timedelta(days=8)
    elif state == "bootstrap":
        repo.state["last_export_at"] = None
    else:
        repo.state["requires_reconcile"] = True
    assert job.run_sync("incremental", scheduled=True) == {"mode": "reconcile"}
    assert reconcile.call_args.kwargs["allow_large_delete"] is False
    incremental.assert_not_called()


def test_explicit_cli_incremental_ignores_scheduler_backoff(runtime):
    repo, engine, incremental, reconcile = runtime
    repo.retry = {"incremental": datetime.now(UTC) + timedelta(minutes=10)}
    assert job.run_sync("incremental", scheduled=False) == {"mode": "incremental"}
    assert incremental.call_count == 1
    reconcile.assert_not_called()


def test_failed_weekly_reconcile_backoff_does_not_dispatch_anything(runtime, monkeypatch):
    monkeypatch.setenv("MUSIC_RECONCILE_INTERVAL_SECONDS", "604800")
    repo, engine, incremental, reconcile = runtime
    repo.state["last_export_at"] -= timedelta(days=8)
    repo.retry = {"reconcile": datetime.now(UTC) + timedelta(minutes=10)}
    assert job.run_sync("incremental", scheduled=True) == {"status": "not-due"}
    incremental.assert_not_called()
    reconcile.assert_not_called()


def test_ambiguity_still_blocks_incremental_during_export_backoff(runtime):
    repo, engine, incremental, reconcile = runtime
    repo.state["requires_reconcile"] = True
    repo.retry = {"reconcile": datetime.now(UTC) + timedelta(minutes=10)}
    assert job.run_sync("incremental", scheduled=True) == {"status": "backoff"}
    incremental.assert_not_called()
    reconcile.assert_not_called()


def test_worker_schedule_checks_are_lock_guarded(runtime):
    repo, engine, incremental, reconcile = runtime
    repo.acquire = False
    with pytest.raises(SyncBusy):
        job.run_sync("incremental", scheduled=True)
    incremental.assert_not_called()
    reconcile.assert_not_called()
    engine.dispose.assert_called_once()


@pytest.mark.parametrize("failed_kind", ["incremental", "reconcile"])
def test_long_upstream_rate_limit_survives_restart_and_blocks_both_jobs(runtime, failed_kind):
    repo, engine, incremental, reconcile = runtime
    repo.state["last_export_at"] -= timedelta(days=8)
    repo.state["last_incremental_at"] -= timedelta(minutes=20)
    repo.runs.append(
        {
            "kind": failed_kind,
            "status": "failed",
            "stats": {
                "rate_limit_until": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
            },
        }
    )
    assert job.run_sync("incremental", scheduled=True) == {"status": "backoff"}
    assert job.run_sync("reconcile", scheduled=True) == {"status": "backoff"}
    with pytest.raises(SyncBusy):
        job.run_sync("reconcile", scheduled=False)
    incremental.assert_not_called()
    reconcile.assert_not_called()


def test_configurable_overlap_for_explicit_incremental(runtime, monkeypatch):
    repo, engine, incremental, reconcile = runtime
    monkeypatch.setenv("MUSIC_SYNC_OVERLAP_HOURS", "24")
    job.run_sync("incremental")
    assert incremental.call_args.kwargs["overlap"] == timedelta(hours=24)


def test_cli_never_echoes_unknown_exception_or_credentials(monkeypatch, capsys):
    def fail(*args, **kwargs):
        raise ValueError("synthetic-test-token in an unsafe upstream exception")

    monkeypatch.setattr(cli, "run_sync", fail)
    with pytest.raises(SystemExit) as error:
        cli._handle(argparse.Namespace(sync_kind="incremental", allow_large_delete=False))
    assert "synthetic-test-token" not in str(error.value)
    assert "synthetic-test-token" not in capsys.readouterr().err


def test_all_cli_commands_discovered_and_override_only_export():
    parser = argparse.ArgumentParser()
    cli.configure(parser.add_subparsers())
    for command in ("bootstrap-import", "sync", "reconcile"):
        args = parser.parse_args([command])
        assert args.handler is cli._handle
        assert not args.allow_large_delete
    assert parser.parse_args(["reconcile", "--allow-large-delete"]).allow_large_delete
    with pytest.raises(SystemExit):
        parser.parse_args(["sync", "--allow-large-delete"])
