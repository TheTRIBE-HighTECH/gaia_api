import base64
import hashlib
import json
from datetime import date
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


def test_prithvi_route_requires_the_existing_ml_key(client):
    route = "/api/ml/analisar/prithvi"
    assert client.get(route).status_code == 401
    assert client.get(route, headers=HEADERS).status_code == 422
    assert client.get("/openapi.json").json()["paths"][route]["get"]["security"] == [{"GaiaApiKey": []}]


def test_prithvi_event_requires_authentication_and_mapped_event(client, monkeypatch):
    from src import prithvi, prithvi_classifier

    route = "/api/ml/analisar/prithvi/classificar"
    params = {
        "lat": -5.0, "lon": -55.0, "evento_mapeado": True,
        "cena": "S2B_MSIL2A_20240428T140709_R110_T21MVP_20240428T171806",
    }
    assert client.get(route, params=params).status_code == 401
    assert client.get("/openapi.json").json()["paths"][route]["get"]["security"] == [{"GaiaApiKey": []}]

    def invoke(**changes):
        return client.get(route, params={**params, **changes}, headers=HEADERS)

    def fake_classifier(*args):
        assert args[2:] == (params["lat"], params["lon"], params["cena"])
        return {"classe": "garimpo", "sintetico": False}

    monkeypatch.setattr(prithvi_classifier, "classify", fake_classifier)
    for invalid in ({"evento_mapeado": False}, {"lat": 12}, {"cena": "http://example.org/a.tif"}):
        assert invoke(**invalid).status_code == 422
    assert invoke().json() == {"classe": "garimpo", "sintetico": False}
    info = client.get("/api/ml/status", headers=HEADERS).json()["prithvi"]["classificacao"]
    assert info["rota"] == route and info["somente_eventos_mapeados"]

    def unavailable(*args):
        raise prithvi.Unavailable("Fonte indisponível.")

    monkeypatch.setattr(prithvi_classifier, "classify", unavailable)
    assert invoke().status_code == 503
