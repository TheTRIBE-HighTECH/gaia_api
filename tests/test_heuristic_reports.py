import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import forensic_timeline
import grilagem_engine
import ingestion


@pytest.fixture
def reports_client():
    app = FastAPI()
    forensic_timeline.register_endpoints(app)
    grilagem_engine.register_endpoints(app)
    return TestClient(app)


def test_timeline_interprets_large_deter_record_as_alert(reports_client, monkeypatch):
    async def fetch_deter(days_back):
        return [{
            "id": "deter-1", "lat": -6.0, "lon": -53.0, "area_ha": 720.0,
            "alert_date": "2023-01-01", "fonte": ingestion.DETER_SOURCE,
            "tipo_pressao": "garimpo", "overlap_ti": "Kayapó",
            "metodo_overlap": ingestion.OVERLAP_METHOD,
        }]

    monkeypatch.setattr(ingestion, "_fetch_deter", fetch_deter)
    response = reports_client.get("/api/forense/timeline?lat=-6&lon=-53&sandbox=false")

    assert response.status_code == 200
    result = response.json()
    assert result["sandbox"] is False
    assert result["fontes_dados"] == [ingestion.DETER_SOURCE]
    assert [event["tipo"] for event in result["eventos"]] == [
        "desmatamento_alerta", "overlap_terra_indigena", "status_atual",
    ]
    assert result["eventos"][1]["metadados"]["metodo_overlap"] == ingestion.OVERLAP_METHOD
    empty = reports_client.get("/api/forense/timeline?lat=0&lon=0&sandbox=false").json()
    assert empty["status_atual"] == "SEM ALERTAS NO RECORTE CONSULTADO"


def test_reports_label_sandbox_and_expose_provider_outage(reports_client, monkeypatch):
    async def unavailable(days_back):
        raise ingestion.IngestionUnavailable("erro de teste do provedor")

    monkeypatch.setattr(ingestion, "_fetch_deter", unavailable)
    routes = ["/api/grilagem", "/api/grilagem/report", "/api/forense/hotspots",
              "/api/forense/timeline?lat=-6&lon=-53", "/api/forense/timeline/report?lat=-6&lon=-53"]
    for route in routes:
        separator = "&" if "?" in route else "?"
        response = reports_client.get(f"{route}{separator}sandbox=false")
        assert response.status_code == 503, route

    demo = reports_client.get("/api/grilagem?sandbox=true").json()
    assert demo["sandbox"] is True
    assert demo["confirmados"] == 0
    assert demo["fontes_dados"] == [ingestion.SANDBOX_SOURCE]
    assert demo["natureza_resultado"] == "triagem_heuristica"
    assert "SIMULAÇÃO" in reports_client.get("/api/grilagem/report?sandbox=true").text
    response = reports_client.get("/api/forense/timeline/report?lat=-6&lon=-53&sandbox=true")
    assert "SIMULAÇÃO" in response.text
