import json

import pytest

from sqlalchemy.engine import make_url

from config import settings
from src import refresh_deter


def test_refresh_uses_real_persisted_ingestion(monkeypatch, capsys):
    def ingest(*, days_back, sandbox, persist):
        assert (days_back, sandbox, persist) == (7, False, True)
        return []

    monkeypatch.setattr(refresh_deter, "ingest", ingest)
    assert refresh_deter.main([]) == 0
    assert json.loads(capsys.readouterr().out)["received"] == 0


def test_refresh_returns_failure_on_provider_error(monkeypatch, capsys):
    def unavailable(**_kwargs):
        raise refresh_deter.IngestionUnavailable("Fonte indisponível no teste")

    monkeypatch.setattr(refresh_deter, "ingest", unavailable)
    assert refresh_deter.main(["--days-back", "3"]) == 1
    assert not capsys.readouterr().out


def test_cloud_run_job_uses_cloud_sql_socket_without_k_service(monkeypatch):
    monkeypatch.setattr(settings, "IS_GCP", False)
    monkeypatch.setattr(settings, "ENV", "local")
    db = settings.DBConfig(backend="auto", database_url="", cloud_sql_conn="project:region:instance")
    assert db.use_postgres
    assert make_url(db.postgres_url).query["host"] == "/cloudsql/project:region:instance"


def test_interval_worker_retries_failures_before_normal_interval(monkeypatch):
    results = iter((1, 0))
    waits = []

    def sleep(seconds):
        waits.append(seconds)
        if len(waits) == 2:
            raise KeyboardInterrupt

    monkeypatch.setattr(refresh_deter, "refresh", lambda _days, _initial_days: next(results))
    monkeypatch.setattr(refresh_deter.time, "sleep", sleep)

    with pytest.raises(KeyboardInterrupt):
        refresh_deter.main(["--interval-minutes", "1440"])
    assert waits == [15 * 60, 1440 * 60]


def test_initial_window_retries_until_a_success_is_persisted(monkeypatch, tmp_path):
    from src.database import DatabaseManager

    database = DatabaseManager(settings.DBConfig(backend="sqlite", sqlite_path=str(tmp_path / "deter.db")))
    ingestion = refresh_deter.ingestion
    monkeypatch.setattr(ingestion, "db", database)
    calls = []

    async def fetch(days_back):
        calls.append(days_back)
        if calls == [7, 30]:
            raise refresh_deter.IngestionUnavailable("Falha temporária")
        return []

    monkeypatch.setattr(ingestion, "_fetch_deter", fetch)
    assert refresh_deter.main([]) == 0
    assert database.get_completed_ingestion_days(ingestion.DETER_SOURCE) == 7

    args = ["--initial-days-back", "30"]
    assert refresh_deter.main(args) == 1
    assert database.get_completed_ingestion_days(ingestion.DETER_SOURCE) == 7
    assert refresh_deter.main(args) == 0
    assert refresh_deter.main(args) == 0
    assert database.get_completed_ingestion_days(ingestion.DETER_SOURCE) == 30
    assert calls == [7, 30, 30, 7]
