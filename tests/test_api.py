import base64
import hashlib
import json
from datetime import date, datetime, timedelta, timezone
from email.utils import format_datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from starlette.datastructures import State


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("REPORT_DB", str(tmp_path / "reports.db"))
    monkeypatch.setenv("CUSTODY_DB", str(tmp_path / "custody.db"))
    import ingestion
    from config.settings import DBConfig
    from database import DatabaseManager
    from src.api import app

    manager = DatabaseManager(DBConfig(backend="sqlite", sqlite_path=str(tmp_path / "api.db")))
    monkeypatch.setattr(app, "state", State({
        "db": manager, "api_key": "local-test-key", "require_api_key": True,
    }))
    monkeypatch.setattr(ingestion, "db", manager)
    return TestClient(app)


HEADERS = {"X-GAIA-API-Key": "local-test-key"}
PIXEL_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aLuoAAAAASUVORK5CYII="
)


def test_backend_sandbox_is_explicit_and_writes_require_a_key(client):
    assert client.get("/ready").json() == {"status": "ready"}
    schema = client.get("/openapi.json").json()
    assert schema["paths"]["/api/ingest"]["post"]["security"] == [{"GaiaApiKey": []}]
    assert client.post("/api/ingest?sandbox=true").status_code == 401
    response = client.post("/api/ingest?sandbox=true", headers=HEADERS)
    assert response.status_code == 200
    assert response.json()["status"] == "completed"
    assert response.json()["total"] == 500
    assert client.get("/api/summary").json()["summary"]["total"] == 0
    assert client.get("/api/summary?sandbox=true").json()["summary"]["total"] == 500
    report = client.get("/api/report/json?sandbox=true").json()
    assert report["sandbox"] is True
    assert "sandbox/synthetic" in report["resumo"]["fontes"]
    assert client.get("/api/report/json").json()["sandbox"] is False
    assert client.get("/api/fractal").json()["sandbox"] is True


def test_ingest_outage_fails_without_populating_either_dataset(client, monkeypatch):
    import ingestion

    fetch = AsyncMock(side_effect=ingestion.IngestionUnavailable("Fonte de teste indisponível."))
    monkeypatch.setattr(ingestion, "_fetch_deter", fetch)
    assert client.post("/api/ingest", headers=HEADERS).status_code == 503
    assert client.get("/api/summary").json()["summary"]["total"] == 0
    assert client.get("/api/summary?sandbox=true").json()["summary"]["total"] == 0
    fetch.assert_awaited_once()


def test_observations_feed_reports_without_merging_with_demo(client, monkeypatch):
    import ingestion
    from gaia_fusion import FIRMSDataSource

    feature = {
        "id": "DETER-test", "geometry": {"type": "Point", "coordinates": [-53.5, -5.1]},
        "properties": {
            "view_date": date.today().isoformat(), "area_ha": 25.0, "classname": "DESMATAMENTO",
        },
    }
    alerts = ingestion.parse_geojson_features([feature], source="DETER-AMZ/INPE")
    monkeypatch.setattr(ingestion, "_fetch_deter", AsyncMock(return_value=alerts))

    def known_fires(source, region):
        csv = "latitude,longitude,acq_date,frp\n-3.25,-53.75,2026-12-05,42\n"
        return source._parse_csv(csv, "VIIRS_SNPP_NRT", region)

    monkeypatch.setattr(FIRMSDataSource, "get_fire_alerts", known_fires)
    assert client.post("/api/ingest", headers=HEADERS).json()["total"] == 1
    report = client.get("/api/report/json").json()
    assert report["sandbox"] is False
    assert report["resumo"]["fontes"] == ["DETER-AMZ/INPE"]
    assert report["resumo"]["area_total_ha"] == 25.0

    fusion = client.get("/api/gaia/amazon", headers=HEADERS).json()
    assert fusion["data_sources"]["deter"] == 1
    assert fusion["data_sources"]["firms"] == 1
    fire, deforestation = fusion["alerts"]
    assert fire["alert_type"] == "fire"
    assert (fire["lat"], fire["lon"]) == (-3.25, -53.75)
    assert fire["area_medida"] is False
    assert deforestation["alert_type"] == "deter_alert"
    assert client.get("/api/summary").json()["summary"]["total"] == 1


def _signed(payload):
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return {"payload": raw, "hash": hashlib.sha256(raw.encode()).hexdigest()}


@pytest.mark.parametrize("map_key", ["", "rejected-test-key"])
def test_gaia_uses_fresh_public_firms_when_area_api_is_unavailable(client, monkeypatch, map_key):
    import ingestion
    from gaia_fusion import requests

    monkeypatch.setenv("NASA_FIRMS_KEY", map_key)
    monkeypatch.setattr(ingestion, "_fetch_deter", AsyncMock(return_value=[]))
    now = datetime.now(timezone.utc)
    recent = now - timedelta(hours=1)
    old = now - timedelta(days=2)
    outside = f"-28,-52,{recent:%Y-%m-%d},{recent:%H%M},110"
    rows = [
        "latitude,longitude,acq_date,acq_time,frp",
        f"-4,-55,{recent:%Y-%m-%d},{recent:%H%M},42",
        f"-4,-55,{old:%Y-%m-%d},{old:%H%M},99",
        outside,
    ]

    def get(_session, url, *, timeout):
        if "/api/area/" in url:
            return SimpleNamespace(status_code=400)
        if "noaa-21" in url:
            return SimpleNamespace(status_code=200, headers={
                "Last-Modified": format_datetime(now - timedelta(hours=7), usegmt=True),
            })
        assert "J1_VIIRS_C2_South_America_24h.csv" in url
        return SimpleNamespace(status_code=200, text="\n".join(rows), headers={
            "Last-Modified": format_datetime(recent, usegmt=True),
        })

    monkeypatch.setattr(requests.Session, "get", get)
    response = client.get("/api/gaia/amazon", headers={"X-GAIA-API-Key": "local-test-key"})
    assert response.status_code == 200
    data = response.json()
    assert data["coverage"]["FIRMS"] == "disponivel"
    assert data["data_sources"]["firms"] == 1
    assert data["alerts"][0]["fonte"] == "NASA/FIRMS"
    assert data["alerts"][0]["satellites_involved"] == ["firms_viirs_noaa20"]


def test_firms_rejects_malformed_csv_but_accepts_no_detections(monkeypatch):
    from gaia_fusion import FIRMSDataSource, FusionUnavailable, REGIONS

    monkeypatch.delenv("NASA_FIRMS_KEY", raising=False)
    source = FIRMSDataSource()
    header = "latitude,longitude,acq_date,acq_time,frp\n"
    recent = datetime.now(timezone.utc) - timedelta(minutes=1)
    response = SimpleNamespace(status_code=200, text=header, headers={
        "Last-Modified": format_datetime(recent, usegmt=True),
    })
    monkeypatch.setattr(source.session, "get", lambda *_args, **_kwargs: response)
    assert source.get_fire_alerts(REGIONS["amazon"]) == []
    response.text = header + "broken,broken,invalid,0000,5\n"
    with pytest.raises(FusionUnavailable):
        source.get_fire_alerts(REGIONS["amazon"])


def test_field_round_trip_checks_bytes_links_and_idempotency(client):
    photo_hash = hashlib.sha256(PIXEL_PNG).hexdigest()
    photo = {
        "id": "photo-1", "alert_id": "alert-1", "timestamp": "2026-12-05T12:00:00Z",
        "lat": -5.1, "lon": -53.5, "hash": photo_hash, "origem": "camera",
    }
    record = {
        "id": "auto-1", "alerta_id": "alert-1", "matricula": "user-1",
        "datetime": "2026-12-05T12:00:00Z", "tipo": "desmatamento", "obs": "Verificação em campo.",
        "fotos": [{"id": photo["id"], "hash": photo_hash}],
    }
    signed = _signed(record)
    assert client.post("/api/field/auto", headers=HEADERS, json=signed).status_code == 409

    def upload(metadata):
        return client.post(
            "/api/field/photo", headers=HEADERS, data={"payload": json.dumps(metadata)},
            files={"file": ("pixel.png", PIXEL_PNG, "image/png")},
        )

    assert upload({**photo, "hash": "0" * 64}).status_code == 422
    saved_photo = upload(photo)
    assert saved_photo.status_code == 200
    assert saved_photo.json()["duplicado"] is False
    assert upload(photo).json()["duplicado"] is True
    assert upload({**photo, "alert_id": "alert-2"}).status_code == 409
    assert client.get("/api/field/photo/photo-1").status_code == 401
    evidence = client.get("/api/field/photo/photo-1", headers=HEADERS)
    assert evidence.content == PIXEL_PNG
    assert evidence.headers["etag"] == f'"{photo_hash}"'

    assert client.post(
        "/api/field/auto", headers=HEADERS, json={**signed, "hash": "0" * 64},
    ).status_code == 422
    saved_auto = client.post("/api/field/auto", headers=HEADERS, json=signed)
    assert saved_auto.status_code == 200
    assert saved_auto.json()["duplicado"] is False
    assert client.post("/api/field/auto", headers=HEADERS, json=signed).json()["duplicado"] is True
    assert client.post(
        "/api/field/auto", headers=HEADERS, json=_signed({**record, "obs": "Outro conteúdo."}),
    ).status_code == 409
    downloaded = client.get("/api/field/auto/auto-1", headers=HEADERS).json()
    assert downloaded["payload"] == signed["payload"]
    assert downloaded["hash"] == signed["hash"]


def test_dashboard_keeps_deter_records_and_reports_failed_refresh(client, monkeypatch):
    import ingestion

    assert 'Alertas DETER' in client.get('/dashboard').text
    assert client.get('/dashboard/demo').status_code == 200
    empty = client.get('/api/dashboard/data').json()
    assert empty['total'] == 0 and empty['alerts'] == [] and empty['update'] is None

    fetch = AsyncMock(return_value=[])
    monkeypatch.setattr(ingestion, '_fetch_deter', fetch)
    assert client.post('/api/ingest', headers=HEADERS).status_code == 200
    current = client.get('/api/dashboard/data').json()
    assert current['total'] == 0
    assert current['update']['last_success_at']

    feature = {
        'id': 'deter-observed',
        'geometry': {'type': 'Point', 'coordinates': [-53, -6]},
        'properties': {'view_date': date.today().isoformat(), 'area_ha': 6, 'classname': 'DESMATAMENTO'},
    }
    observed = ingestion.parse_geojson_features([feature], ingestion.DETER_SOURCE)
    fetch.return_value = observed
    assert client.post('/api/ingest', headers=HEADERS).status_code == 200
    assert client.post('/api/ingest?sandbox=true', headers=HEADERS).status_code == 200
    loaded = client.get('/api/dashboard/data?days=7').json()
    assert loaded['total'] == 1 and loaded['source'] == ingestion.DETER_SOURCE
    assert [alert['id'] for alert in loaded['alerts']] == ['deter-observed']
    assert loaded['update']['status'] == 'completed'
    assert loaded['period']['start'] <= loaded['alerts'][0]['alert_date'] <= loaded['period']['end']

    fetch.side_effect = ingestion.IngestionUnavailable('Falha simulada')
    assert client.post('/api/ingest', headers=HEADERS).status_code == 503
    after_failure = client.get('/api/dashboard/data?days=7').json()
    assert after_failure['update']['status'] == 'failed'
    assert after_failure['update']['last_success_at'] == loaded['update']['last_success_at']
    assert after_failure['alerts'] == loaded['alerts']
