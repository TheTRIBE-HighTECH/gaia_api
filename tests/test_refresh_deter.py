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

    monkeypatch.setattr(refresh_deter, "refresh", lambda _days: next(results))
    monkeypatch.setattr(refresh_deter.time, "sleep", sleep)

    with pytest.raises(KeyboardInterrupt):
        refresh_deter.main(["--interval-minutes", "1440"])
    assert waits == [15 * 60, 1440 * 60]
