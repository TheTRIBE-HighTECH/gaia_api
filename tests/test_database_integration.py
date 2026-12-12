"""Integração de persistência e migração nos dois bancos suportados."""
import hashlib
import json
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError

from config.settings import DBConfig
from src import database as database_module


@pytest.fixture(params=("sqlite", "postgresql"))
def database(request, tmp_path):
    if request.param == "sqlite":
        settings = DBConfig(sqlite_path=str(tmp_path / "gaia.db"), backend="sqlite")
        manager = database_module.DatabaseManager(settings)
        yield manager
        manager._engine.dispose()
        return

    url = os.getenv("GAIA_TEST_POSTGRES_URL")
    if not url:
        pytest.skip("Configure GAIA_TEST_POSTGRES_URL para validar PostgreSQL")
    schema = f"gaia_test_{uuid4().hex}"
    parsed = make_url(DBConfig(database_url=url).postgres_url)
    admin = create_engine(parsed)
    with admin.begin() as conn:
        conn.execute(text(f"CREATE SCHEMA {schema}"))
    settings = DBConfig(
        backend="postgresql",
        database_url=parsed.update_query_dict({"options": f"-csearch_path={schema}"}).render_as_string(
            hide_password=False
        ),
    )
    manager = database_module.DatabaseManager(settings)
    try:
        yield manager
    finally:
        manager._engine.dispose()
        with admin.begin() as conn:
            conn.execute(text(f"DROP SCHEMA {schema} CASCADE"))
        admin.dispose()


def alert(id, source="DETER-AMZ/INPE"):
    return {
        "id": id,
        "alert_date": datetime.now(timezone.utc).date().isoformat(),
        "lon": -54.5,
        "lat": -6.5,
        "area_ha": 85,
        "risk_score": 0.8,
        "nivel_risco": "CRÍTICO",
        "fonte": source,
    }


def test_alerts_are_atomic_and_partitioned(database):
    real = alert("deter-01")
    sandbox = alert("sandbox-01", "sandbox/synthetic")
    assert database.ping()
    assert database.save_ingestion(
        [real], real["fonte"], "deter", "real-hash", {"metodo_overlap": "bbox_aproximada"}
    ) == 1
    assert database.save_ingestion([real], real["fonte"], "deter", "real-retry", {}) == 0
    assert database.save_ingestion([sandbox], sandbox["fonte"], None, "sandbox-hash", {}, sandbox=True) == 1
    with pytest.raises(ValueError, match="simulados"):
        database.save_ingestion([sandbox], real["fonte"], "deter", "invalid", {})

    with pytest.raises(IntegrityError):
        database.save_ingestion(
            [alert("rollback-01"), {**alert("rollback-02"), "alert_date": None}],
            real["fonte"], "deter", "failed", {},
        )

    assert database.get_alerts_summary()["total"] == 1
    assert database.get_alerts_summary(sandbox=True)["total"] == 1
    report = database.get_alerts_for_report()
    assert [row["id"] for row in report] == [real["id"]]
    assert report[0]["metodo_overlap"] == "bbox_aproximada"
    assert [row["id"] for row in database.get_top_alerts(sandbox=True)] == [sandbox["id"]]
    assert database.execute("""
        SELECT a.id, p.data_hash FROM deforestation_alerts a
        JOIN data_provenance p ON a.provenance_id = p.id ORDER BY a.id
    """) == [{"id": "deter-01", "data_hash": "real-hash"}, {"id": "sandbox-01", "data_hash": "sandbox-hash"}]
    assert database.execute("SELECT COUNT(*) AS count FROM data_provenance") == [{"count": 2}]


def test_field_photo_integrity_and_auto_idempotency(database):
    content = b"foto"
    photo_hash = hashlib.sha256(content).hexdigest()
    photo_json = json.dumps({"alert_id": "alert-1"})
    auto_json = json.dumps({"alerta_id": "alert-1"})
    auto_hash = hashlib.sha256(auto_json.encode()).hexdigest()
    links = {"photo-1": photo_hash}

    with pytest.raises(database_module.FieldConflict, match="Fotos vinculadas"):
        database.save_field_auto("auto-1", auto_json, auto_hash, photos=links, alert_id="alert-1")
    assert database.get_field_auto("auto-1") is None
    assert database.save_field_photo("photo-1", photo_json, photo_hash, content, "image/jpeg")
    assert not database.save_field_photo("photo-1", photo_json, photo_hash, content, "image/jpeg")
    with pytest.raises(database_module.FieldConflict):
        database.save_field_photo("photo-1", photo_json, photo_hash, b"foto alterada", "image/jpeg")
    with pytest.raises(database_module.FieldConflict, match="Fotos vinculadas"):
        database.save_field_auto("auto-1", auto_json, auto_hash, photos=links, alert_id="alert-2")

    def save():
        return database.save_field_auto("auto-1", auto_json, auto_hash, photos=links, alert_id="alert-1")

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: save(), range(8)))
    assert results.count(True) == 1
    assert database.get_field_photo("photo-1")["content"] == content
    assert database.get_field_auto("auto-1")["sha256"] == auto_hash
    with pytest.raises(database_module.FieldConflict, match="Identificador"):
        database.save_field_auto("auto-1", "{}", auto_hash)


def test_existing_schema_keeps_historical_rows(database):
    with database._engine.begin() as conn:
        conn.execute(text("""
            CREATE TABLE field_photos (
                id TEXT PRIMARY KEY, alert_id TEXT, origem TEXT, hash TEXT
            )
        """))
        conn.execute(text("INSERT INTO field_photos VALUES ('old-photo', 'old-alert', 'camera', 'old-hash')"))
        conn.execute(text("CREATE TABLE field_autos (id TEXT PRIMARY KEY, custom_data TEXT NOT NULL)"))
        conn.execute(text("INSERT INTO field_autos VALUES ('old-auto', 'preservado')"))
        conn.execute(text("""
            CREATE TABLE data_provenance (
                id INTEGER PRIMARY KEY, source TEXT NOT NULL, endpoint TEXT, data_hash TEXT NOT NULL,
                metadata TEXT, created_at TEXT, verified INTEGER
            )
        """))
        conn.execute(text("""
            INSERT INTO data_provenance (id, source, data_hash) VALUES (1, 'DETER-AMZ', 'old-a')
        """))
        conn.execute(text("""
            CREATE TABLE deforestation_alerts (
                id TEXT PRIMARY KEY, alert_date TEXT NOT NULL, lon REAL, lat REAL, area_ha REAL,
                tipo_pressao TEXT, estado TEXT, municipio TEXT, overlap_ti TEXT, overlap_uc TEXT,
                risk_score REAL, nivel_risco TEXT, biome TEXT, provenance_id INTEGER,
                hash_integridade TEXT, fonte TEXT, created_at TEXT
            )
        """))
        conn.execute(text("""
            INSERT INTO deforestation_alerts (id, alert_date, fonte, provenance_id)
            VALUES ('hist-sandbox', '2023-01-01', 'sandbox/synthetic', 1)
        """))
        conn.execute(text("""
            INSERT INTO deforestation_alerts (id, alert_date, fonte, provenance_id)
            VALUES ('hist-real', '2023-01-01', 'DETER-AMZ/INPE', 1)
        """))
        conn.execute(text("""
            INSERT INTO deforestation_alerts (id, alert_date, fonte, provenance_id)
            VALUES ('hist-fusion', '2023-01-01', 'GAIA Fusion/landsat', 1)
        """))
        conn.execute(text("""
            CREATE TABLE ingestion_status (
                source TEXT PRIMARY KEY, attempted_at TEXT NOT NULL, status TEXT NOT NULL, last_success_at TEXT
            )
        """))
        conn.execute(text("""
            INSERT INTO ingestion_status (source, attempted_at, status, last_success_at)
            VALUES ('DETER-AMZ/INPE', '2023-01-01', 'completed', '2023-01-01')
        """))

    assert database.get_field_photo("old-photo") is None
    assert database.get_field_auto("old-auto") is None
    assert database.execute("""
        SELECT * FROM field_photos_legacy WHERE id = 'old-photo'
    """) == [{"id": "old-photo", "alert_id": "old-alert", "origem": "camera", "hash": "old-hash"}]
    assert database.execute("SELECT custom_data FROM field_autos_legacy") == [{"custom_data": "preservado"}]
    assert [row["id"] for row in database.get_alerts_for_report()] == ["hist-real"]
    assert [row["id"] for row in database.get_alerts_for_report(sandbox=True)] == ["hist-fusion", "hist-sandbox"]
    assert database.get_completed_ingestion_days("DETER-AMZ/INPE") == 0
    assert database.get_dashboard_alerts("DETER-AMZ/INPE", "2023-01-01", "2023-01-01")["update"]["status"] == "completed"


def test_deter_dashboard_refresh_status_handles_overlapping_runs(database):
    source = "DETER-AMZ/INPE"
    old = "2026-12-08T08:00:00.000000+00:00"
    recent = "2026-12-08T08:01:00.000000+00:00"
    finished = "2026-12-08T08:02:00.000000+00:00"
    database.record_ingestion_status(source, recent, "failed")
    database.record_ingestion_status(source, old, "completed", finished, days_back=30)
    assert database.get_completed_ingestion_days(source) == 30
    data = database.get_dashboard_alerts(source, "2026-12-08", "2026-12-08")
    assert data == {
        "total": 0, "alerts": [],
        "update": {"status": "failed", "attempted_at": recent, "last_success_at": finished},
    }
